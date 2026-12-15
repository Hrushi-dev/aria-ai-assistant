// Aria AI Assistant Web Console + Dynamic Island (Ctrl+Alt Voice + Cloud/Local Voice Switch)
import * as workspaceAuth from './workspaceAuth.js';

const islandEl = document.getElementById('dynamic-island');
const islandToggleBtn = document.getElementById('island-toggle-btn');
const islandStateText = document.getElementById('island-state-text');
const islandTranscript = document.getElementById('island-transcript');
const islandModeChip = document.getElementById('island-mode-chip');
const islandQuickForm = document.getElementById('island-quick-form');
const islandQuickInput = document.getElementById('island-quick-input');
const islandTtsToggle = document.getElementById('island-tts-toggle');
const islandCloseBtn = document.getElementById('island-close-btn');

const chatFeed = document.getElementById('chat-feed');
const chatForm = document.getElementById('chat-form');
const chatInput = document.getElementById('chat-input');
const micInlineBtn = document.getElementById('mic-inline-btn');
const autonomyToggle = document.getElementById('autonomy-mode-toggle');
const tgStatusPill = document.getElementById('tg-status-pill');
const bridgeStatusPill = document.getElementById('bridge-status-pill');
const workspaceStatusPill = document.getElementById('workspace-status-pill');

function getWorkspaceHeaders(extra = {}) {
  const token = workspaceAuth.getAccessToken();
  return {
    ...extra,
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
}

let currentMode = 'CLOUD';
let ttsEnabled = true;
let isListening = false;
let recognition = null;
let activeMdTab = 'todos';
let cachedMarkdown = {};

// ─── Speech Synthesis (TTS) ─────────────────────────────────────────────────
function speakText(text) {
  if (!ttsEnabled || !('speechSynthesis' in window)) return;
  try {
    window.speechSynthesis.cancel();
    const clean = String(text)
      .replace(/[*_`#]/g, '')
      .replace(/https?:\/\/\S+/g, 'link')
      .slice(0, 260);
    const utter = new SpeechSynthesisUtterance(clean);
    utter.rate = 1.05;
    window.speechSynthesis.speak(utter);
  } catch {
    // Ignore browser TTS errors
  }
}

// ─── Engine Mode Sync ───────────────────────────────────────────────────────
function updateEngineUI(mode) {
  currentMode = String(mode || 'CLOUD').toUpperCase();
  document.querySelectorAll('.engine-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.mode === currentMode);
  });
  islandModeChip.textContent = currentMode;
  islandModeChip.classList.toggle('local', currentMode === 'LOCAL');
}

async function setEngineMode(mode, silent = false) {
  const res = await fetch('/api/engine', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode }),
  });
  const data = await res.json();
  if (data.ok) {
    updateEngineUI(data.mode);
    if (!silent) {
      const msg =
        data.mode === 'LOCAL'
          ? 'Switched to local mode.'
          : `Switched to ${data.mode} mode.`;
      appendMessage('assistant', `🔄 ${msg}`);
      islandTranscript.textContent = `🔄 ${msg}`;
      speakText(msg);
    }
  }
}

// ─── Dynamic Island & Ctrl+Alt Voice Activation ─────────────────────────────
function setIslandExpanded(expanded) {
  islandEl.classList.toggle('expanded', expanded);
  if (expanded) {
    setTimeout(() => islandQuickInput.focus(), 60);
  }
}

function stopVoiceRecognition() {
  isListening = false;
  islandEl.classList.remove('listening');
  islandStateText.textContent = 'Ctrl + Alt to speak';
  if (recognition) {
    try {
      recognition.stop();
    } catch {
      // ignore
    }
  }
}

function handleVoiceOrTextSwitch(transcript) {
  const lower = transcript.toLowerCase();
  const localPhrases = [
    'switch to local',
    'use local',
    'local mode',
    'change to local',
    'use ollama',
    'go offline',
  ];
  const cloudPhrases = [
    'switch to cloud',
    'use cloud',
    'cloud mode',
    'change to cloud',
    'use gemini',
    'go online',
  ];

  if (localPhrases.some((p) => lower.includes(p))) {
    void setEngineMode('LOCAL');
    return true;
  }
  if (cloudPhrases.some((p) => lower.includes(p))) {
    void setEngineMode('CLOUD');
    return true;
  }
  if (lower.includes('switch to openrouter') || lower.includes('use openrouter')) {
    void setEngineMode('OPENROUTER');
    return true;
  }
  if (lower.includes('switch to groq') || lower.includes('use groq')) {
    void setEngineMode('GROQ');
    return true;
  }
  return false;
}

function startVoiceRecognition() {
  setIslandExpanded(true);
  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;

  if (!SpeechRec) {
    islandStateText.textContent = 'Type command (mic API unavailable)';
    islandTranscript.textContent =
      'Browser SpeechRecognition is unavailable here — type your command below (e.g. "switch to local").';
    islandQuickInput.focus();
    return;
  }

  if (isListening) {
    stopVoiceRecognition();
    return;
  }

  recognition = new SpeechRec();
  recognition.lang = 'en-US';
  recognition.interimResults = true;
  recognition.maxAlternatives = 1;

  isListening = true;
  islandEl.classList.add('listening');
  islandStateText.textContent = 'Listening...';
  islandTranscript.textContent = '🎙️ Listening... say a command or "switch to local" / "switch to cloud"';

  let finalTranscript = '';

  recognition.onresult = (event) => {
    let interim = '';
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const text = event.results[i][0].transcript;
      if (event.results[i].isFinal) {
        finalTranscript += text;
      } else {
        interim += text;
      }
    }
    const display = (finalTranscript || interim).trim();
    if (display) {
      islandTranscript.textContent = `🗣️ "${display}"`;
      islandQuickInput.value = display;
    }
  };

  recognition.onerror = (event) => {
    isListening = false;
    islandEl.classList.remove('listening');
    islandStateText.textContent = 'Ctrl + Alt to speak';
    islandTranscript.textContent = `Mic notice (${event.error}) — type your command below or retry Ctrl+Alt.`;
    islandQuickInput.focus();
  };

  recognition.onend = () => {
    isListening = false;
    islandEl.classList.remove('listening');
    islandStateText.textContent = 'Ctrl + Alt to speak';
    const cmd = finalTranscript.trim();
    if (cmd) {
      islandQuickInput.value = '';
      if (!handleVoiceOrTextSwitch(cmd)) {
        void sendCommand(cmd, true);
      }
    }
  };

  try {
    recognition.start();
  } catch {
    stopVoiceRecognition();
  }
}

// Global Ctrl + Alt hotkey listener
window.addEventListener('keydown', (e) => {
  if (e.ctrlKey && e.altKey && !e.repeat) {
    e.preventDefault();
    if (isListening) {
      stopVoiceRecognition();
    } else {
      startVoiceRecognition();
    }
  } else if (e.key === 'Escape' && islandEl.classList.contains('expanded')) {
    stopVoiceRecognition();
    setIslandExpanded(false);
  }
});

islandToggleBtn.addEventListener('click', (e) => {
  if (e.target === islandModeChip) return;
  if (isListening) {
    stopVoiceRecognition();
  } else {
    startVoiceRecognition();
  }
});

islandModeChip.addEventListener('click', (e) => {
  e.stopPropagation();
  const next = currentMode === 'LOCAL' ? 'CLOUD' : 'LOCAL';
  void setEngineMode(next);
});

islandTtsToggle.addEventListener('click', () => {
  ttsEnabled = !ttsEnabled;
  islandTtsToggle.textContent = ttsEnabled ? '🔊 TTS On' : '🔇 TTS Off';
});

islandCloseBtn.addEventListener('click', () => {
  stopVoiceRecognition();
  setIslandExpanded(false);
});

islandQuickForm.addEventListener('submit', (e) => {
  e.preventDefault();
  const val = islandQuickInput.value.trim();
  if (!val) return;
  islandQuickInput.value = '';
  if (!handleVoiceOrTextSwitch(val)) {
    void sendCommand(val, true);
  }
});

// ─── Chat & Command Pipeline ────────────────────────────────────────────────
function appendMessage(role, text, extraNode = null) {
  const div = document.createElement('div');
  div.className = `msg ${role}`;
  div.textContent = text;
  if (extraNode) div.appendChild(extraNode);
  chatFeed.appendChild(div);
  chatFeed.scrollTop = chatFeed.scrollHeight;
}

function createScreenshotNode(base64Png) {
  const img = document.createElement('img');
  img.className = 'chat-screenshot';
  img.alt = 'Windows Desktop Screenshot';
  img.src = `data:image/png;base64,${base64Png}`;
  return img;
}

function createApprovalNode(id, title, details) {
  const box = document.createElement('div');
  box.className = 'approval-card';
  const info = document.createElement('div');
  info.textContent = `${title}\n${details}`;
  box.appendChild(info);

  const actions = document.createElement('div');
  actions.className = 'approval-actions';

  const approveBtn = document.createElement('button');
  approveBtn.type = 'button';
  approveBtn.className = 'btn-primary';
  approveBtn.textContent = '✅ Approve';

  const rejectBtn = document.createElement('button');
  rejectBtn.type = 'button';
  rejectBtn.className = 'btn-danger';
  rejectBtn.textContent = '❌ Reject';

  const handleDecision = async (decision) => {
    approveBtn.disabled = true;
    rejectBtn.disabled = true;
    const res = await fetch(`/api/approvals/${id}`, {
      method: 'POST',
      headers: getWorkspaceHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ decision }),
    });
    const data = await res.json();
    const imgNode = data.screenshotBase64 ? createScreenshotNode(data.screenshotBase64) : null;
    appendMessage('assistant', data.reply || 'Done.', imgNode);
    void loadMemory();
  };

  approveBtn.addEventListener('click', () => void handleDecision('approve'));
  rejectBtn.addEventListener('click', () => void handleDecision('reject'));

  actions.appendChild(approveBtn);
  actions.appendChild(rejectBtn);
  box.appendChild(actions);
  return box;
}

function showTypingIndicator() {
  const div = document.createElement('div');
  div.className = 'msg assistant typing-bubble';
  div.innerHTML = '<span>Aria is thinking</span><span class="typing-dots"><span></span><span></span><span></span></span>';
  chatFeed.appendChild(div);
  chatFeed.scrollTop = chatFeed.scrollHeight;
  return div;
}

async function sendCommand(text, fromVoice = false) {
  appendMessage('user', text);
  const typingEl = showTypingIndicator();
  if (fromVoice) {
    islandStateText.textContent = 'Thinking...';
    islandTranscript.textContent = '⏳ Aria is thinking...';
  }

  try {
    const res = await fetch('/api/command', {
      method: 'POST',
      headers: getWorkspaceHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        text,
        autonomyMode: autonomyToggle.checked,
      }),
    });
    const data = await res.json();
    typingEl.remove();

    if (data.error) {
      appendMessage('assistant', `❌ ${data.error}`);
      if (fromVoice) islandTranscript.textContent = `❌ ${data.error}`;
      return;
    }

    if (data.mode) updateEngineUI(data.mode);

    if (data.uiAction === 'start_voice') {
      startVoiceRecognition();
    } else if (data.uiAction === 'stop_voice') {
      stopVoiceRecognition();
    }

    if (data.type === 'plan_approval' && data.plan) {
      const node = createApprovalNode(data.plan.goal_id, '📋 Scope Contract Proposed', data.scopeCard);
      appendMessage('assistant', 'Review execution plan:', node);
    } else if (data.type === 'approval_required' && Array.isArray(data.pendingApprovals)) {
      for (const item of data.pendingApprovals) {
        const node = createApprovalNode(
          item.id,
          `⚠️ High-Risk Action: ${item.task.action}`,
          item.task.summary
        );
        appendMessage('assistant', data.reply || 'Approval required:', node);
      }
    } else {
      const imgNode = data.screenshotBase64 ? createScreenshotNode(data.screenshotBase64) : null;
      appendMessage('assistant', data.reply || 'Done.', imgNode);
      if (fromVoice) {
        islandTranscript.textContent = `🤖 ${data.reply || 'Done.'}`;
        speakText(data.reply || '');
      }
    }

    void loadMemory();
  } catch (err) {
    typingEl.remove();
    const errMsg = `❌ Connection error: ${err instanceof Error ? err.message : String(err)}`;
    appendMessage('assistant', errMsg);
    if (fromVoice) islandTranscript.textContent = errMsg;
  } finally {
    if (!isListening) {
      islandStateText.textContent = 'Ctrl + Alt to speak';
    }
  }
}

chatForm.addEventListener('submit', (e) => {
  e.preventDefault();
  const val = chatInput.value.trim();
  if (!val) return;
  chatInput.value = '';
  void sendCommand(val, false);
});

micInlineBtn.addEventListener('click', () => startVoiceRecognition());

document.querySelectorAll('.quick-cmd').forEach((btn) => {
  btn.addEventListener('click', () => {
    void sendCommand(btn.dataset.cmd || '');
  });
});

document.querySelectorAll('.engine-btn').forEach((btn) => {
  btn.addEventListener('click', () => {
    void setEngineMode(btn.dataset.mode || 'CLOUD');
  });
});

// ─── Tabs ───────────────────────────────────────────────────────────────────
document.querySelectorAll('.tab-btn').forEach((btn) => {
  btn.addEventListener('click', () => {
    const tab = btn.dataset.tab;
    document.querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b === btn));
    document.querySelectorAll('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === `tab-${tab}`));
    if (tab === 'memory') void loadMemory();
    if (tab === 'daemon') void loadStatus();
    if (tab === 'workspace' && workspaceAuth.getAccessToken()) void loadCalendarEvents();
  });
});

// ─── Obsidian Memory UI ─────────────────────────────────────────────────────
async function loadMemory() {
  const res = await fetch('/api/memory');
  const data = await res.json();
  cachedMarkdown = data.markdown || {};

  const todoList = document.getElementById('todo-list');
  todoList.innerHTML = '';
  for (const t of data.todos || []) {
    const li = document.createElement('li');
    li.className = `item-row ${t.completed ? 'done' : ''}`;
    const span = document.createElement('span');
    span.textContent = t.task;
    li.appendChild(span);

    const actions = document.createElement('div');
    actions.className = 'btn-row';
    if (!t.completed) {
      const doneBtn = document.createElement('button');
      doneBtn.type = 'button';
      doneBtn.className = 'btn-secondary';
      doneBtn.textContent = '✓';
      doneBtn.onclick = async () => {
        await fetch(`/api/todos/${t.id}/complete`, { method: 'POST' });
        void loadMemory();
      };
      actions.appendChild(doneBtn);
    }
    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'btn-danger';
    delBtn.textContent = '✕';
    delBtn.onclick = async () => {
      await fetch(`/api/todos/${t.id}`, { method: 'DELETE' });
      void loadMemory();
    };
    actions.appendChild(delBtn);
    li.appendChild(actions);
    todoList.appendChild(li);
  }

  const remList = document.getElementById('reminder-list');
  remList.innerHTML = '';
  for (const r of data.reminders || []) {
    const li = document.createElement('li');
    li.className = `item-row ${r.active ? '' : 'done'}`;
    const span = document.createElement('span');
    span.textContent = `[${r.dueTime}] ${r.text}`;
    li.appendChild(span);
    if (r.active) {
      const disBtn = document.createElement('button');
      disBtn.type = 'button';
      disBtn.className = 'btn-secondary';
      disBtn.textContent = 'Dismiss';
      disBtn.onclick = async () => {
        await fetch(`/api/reminders/${r.id}/dismiss`, { method: 'POST' });
        void loadMemory();
      };
      li.appendChild(disBtn);
    }
    remList.appendChild(li);
  }

  const notesList = document.getElementById('notes-list');
  notesList.innerHTML = '';
  for (const n of data.notes || []) {
    const li = document.createElement('li');
    li.className = 'item-row';
    li.textContent = `📄 ${n.title}.md — ${n.content.slice(0, 70)}`;
    notesList.appendChild(li);
  }

  document.getElementById('markdown-preview').textContent = cachedMarkdown[activeMdTab] || '';
}

document.querySelectorAll('.md-tab').forEach((btn) => {
  btn.addEventListener('click', () => {
    activeMdTab = btn.dataset.md || 'todos';
    document.querySelectorAll('.md-tab').forEach((b) => b.classList.toggle('active', b === btn));
    document.getElementById('markdown-preview').textContent = cachedMarkdown[activeMdTab] || '';
  });
});

document.getElementById('todo-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const inp = document.getElementById('todo-input');
  await fetch('/api/todos', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ task: inp.value }),
  });
  inp.value = '';
  void loadMemory();
});

document.getElementById('reminder-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const textInp = document.getElementById('reminder-input');
  const dueInp = document.getElementById('reminder-due');
  await fetch('/api/reminders', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text: textInp.value, dueTime: dueInp.value || null }),
  });
  textInp.value = '';
  dueInp.value = '';
  void loadMemory();
});

document.getElementById('note-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const titleInp = document.getElementById('note-title');
  const bodyInp = document.getElementById('note-content');
  await fetch('/api/notes', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title: titleInp.value, content: bodyInp.value }),
  });
  titleInp.value = '';
  bodyInp.value = '';
  void loadMemory();
});

// ─── Janitor UI ─────────────────────────────────────────────────────────────
document.getElementById('janitor-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const goal = document.getElementById('janitor-goal').value;
  const dryRun = document.getElementById('janitor-dryrun').checked;
  const out = document.getElementById('janitor-output');
  out.textContent = '⏳ Planning & running Guardian policy checks...';

  const res = await fetch('/api/janitor/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ goal, dryRun }),
  });
  const data = await res.json();
  if (data.error) {
    out.textContent = `❌ ${data.error}`;
    return;
  }

  out.innerHTML = '';
  const header = document.createElement('div');
  header.className = 'item-row';
  header.textContent = `${data.session.dryRun ? '[DRY RUN]' : '[EXECUTED]'} ${data.session.goal} — Reclaimed: ${data.session.totalReclaimedGb} GB`;
  out.appendChild(header);

  for (const r of data.session.results) {
    const row = document.createElement('div');
    row.className = 'item-row';
    row.textContent = `${r.status_icon} [Risk ${r.risk_level}] ${r.action_summary} — ${r.note}`;
    out.appendChild(row);
  }
});

// ─── System & Telegram Status ───────────────────────────────────────────────
function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function renderTelegramDetail(tg) {
  const detail = document.getElementById('telegram-detail');
  if (!tg.configured) {
    tgStatusPill.textContent = 'Telegram: Token Missing';
    tgStatusPill.className = 'status-badge status-warn';
    detail.innerHTML = `
      <div><strong>Status:</strong> Standby (<code>TELEGRAM_BOT_TOKEN</code> not set in environment)</div>
      <div><strong>Daemon Engine:</strong> Node.js Bot API Long-Polling Ready</div>
      <div class="muted-text">Add <code>TELEGRAM_BOT_TOKEN</code> (and optionally <code>MY_TELEGRAM_USER_ID</code>) to your environment variables, then click Start / Restart Polling.</div>
    `;
    return;
  }

  if (tg.lastError) {
    tgStatusPill.textContent = 'Telegram: Error';
    tgStatusPill.className = 'status-badge status-err';
  } else if (tg.running) {
    tgStatusPill.textContent = `Telegram: @${tg.botUsername || 'Online'}`;
    tgStatusPill.className = 'status-badge status-ok';
  } else {
    tgStatusPill.textContent = 'Telegram: Ready';
    tgStatusPill.className = 'status-badge status-ok';
  }

  detail.innerHTML = `
    <div><strong>Configured:</strong> ${tg.configured ? '✅ Yes' : '❌ No'}</div>
    <div><strong>Bot Username:</strong> ${tg.botUsername ? '@' + escapeHtml(tg.botUsername) : '—'}</div>
    <div><strong>Polling Running:</strong> ${tg.running ? '🟢 Active' : '⚪ Stopped'}</div>
    <div><strong>Owner Restriction:</strong> ${tg.allowedUserIdConfigured ? '🔒 Restricted to MY_TELEGRAM_USER_ID' : '🔓 Open (MY_TELEGRAM_USER_ID unset)'}</div>
    <div><strong>Updates Processed:</strong> ${Number(tg.updatesProcessed ?? 0)}</div>
    <div><strong>Last Poll:</strong> ${escapeHtml(tg.lastPollAt || '—')}</div>
    ${tg.lastError ? `<div style="color:#fca5a5"><strong>Last Error:</strong> ${escapeHtml(tg.lastError)}</div>` : ''}
  `;
}

function renderBridgeDetail(bridge) {
  const detail = document.getElementById('bridge-detail');
  const connected = Boolean(bridge && bridge.connected);

  if (bridgeStatusPill) {
    if (connected) {
      bridgeStatusPill.textContent = `PC Bridge: ${bridge.hostname || 'Connected'}`;
      bridgeStatusPill.className = 'status-badge status-ok clickable-badge';
    } else {
      bridgeStatusPill.textContent = 'PC Bridge: Offline';
      bridgeStatusPill.className = 'status-badge status-warn clickable-badge';
    }
  }

  if (!detail) return;
  if (!connected) {
    detail.innerHTML = `
      <div><strong>Status:</strong> ⚪ Offline (waiting for <code>pc-bridge.mjs</code>)</div>
      <div><strong>Desktop Control:</strong> Ready once connected</div>
      <div><strong>Local 7B Ollama:</strong> Auto-detected on your PC when connected</div>
    `;
    return;
  }

  const models = Array.isArray(bridge.ollamaModels) && bridge.ollamaModels.length
    ? bridge.ollamaModels.map((m) => escapeHtml(m)).join(', ')
    : 'None detected';

  detail.innerHTML = `
    <div><strong>Status:</strong> 🟢 Connected (${escapeHtml(bridge.hostname || 'PC')})</div>
    <div><strong>OS / User:</strong> ${escapeHtml(bridge.platform || 'win32')} (${escapeHtml(bridge.username || 'user')})</div>
    <div><strong>Local Ollama:</strong> ${bridge.ollamaAvailable ? `✅ Online (${models})` : '⚪ Not running on localhost:11434'}</div>
    <div><strong>Jobs Completed:</strong> ${Number(bridge.jobsCompleted ?? 0)}</div>
    <div><strong>Last Heartbeat:</strong> ${escapeHtml(bridge.lastHeartbeatAt || '—')}</div>
  `;
}

async function loadStatus() {
  const res = await fetch('/api/status');
  const data = await res.json();
  updateEngineUI(data.mode);
  renderTelegramDetail(data.telegram || {});
  renderBridgeDetail(data.bridge || {});

  const provEl = document.getElementById('providers-detail');
  const p = data.providers || {};
  const b = data.bridge || {};
  provEl.innerHTML = `
    <div><strong>Active Mode:</strong> ${escapeHtml(data.mode)} (${escapeHtml(data.model)})</div>
    <div><strong>Gemini API:</strong> ${p.gemini ? '✅ Configured' : '⚪ Not configured (fast-path active)'}</div>
    <div><strong>OpenRouter:</strong> ${p.openrouter ? '✅ Configured' : '⚪ Not configured'}</div>
    <div><strong>Groq:</strong> ${p.groq ? '✅ Configured' : '⚪ Not configured'}</div>
    <div><strong>Local Ollama (7B):</strong> ${b.connected && b.ollamaAvailable ? `✅ Connected via PC Bridge (${escapeHtml((b.ollamaModels || []).join(', ') || 'qwen2.5:7b')})` : 'Relays via Windows PC Bridge or localhost:11434'}</div>
  `;

  const projEl = document.getElementById('projects-detail');
  projEl.innerHTML = '';
  for (const proj of data.projects || []) {
    const card = document.createElement('div');
    card.className = 'project-card';
    card.innerHTML = `<strong>${escapeHtml(proj.id)}</strong> (${escapeHtml(proj.type)})<div class="muted-text">${escapeHtml(proj.description)}</div><code>${escapeHtml(proj.start_cmd)}</code>`;
    projEl.appendChild(card);
  }
}

async function refreshBridgeStatus() {
  try {
    const res = await fetch('/api/bridge/status');
    const bridge = await res.json();
    renderBridgeDetail(bridge);
  } catch {
    // ignore transient poll failures
  }
}

if (bridgeStatusPill) {
  bridgeStatusPill.addEventListener('click', () => {
    const daemonBtn = document.querySelector('.tab-btn[data-tab="daemon"]');
    if (daemonBtn) daemonBtn.click();
  });
}

const bridgeRefreshBtn = document.getElementById('bridge-refresh-btn');
if (bridgeRefreshBtn) {
  bridgeRefreshBtn.addEventListener('click', () => void refreshBridgeStatus());
}

document.getElementById('tg-refresh-btn').addEventListener('click', async () => {
  const res = await fetch('/api/telegram/status');
  const tg = await res.json();
  renderTelegramDetail(tg);
});

document.getElementById('tg-restart-btn').addEventListener('click', async () => {
  const res = await fetch('/api/telegram/restart', { method: 'POST' });
  const tg = await res.json();
  renderTelegramDetail(tg);
});

// ─── Confirmation Modal & Google Workspace (Gmail & Calendar) ───────────────
function showConfirmModal(title, details, confirmLabel = 'Confirm') {
  return new Promise((resolve) => {
    const backdrop = document.getElementById('confirm-modal-backdrop');
    const titleEl = document.getElementById('confirm-modal-title');
    const bodyEl = document.getElementById('confirm-modal-body');
    const okBtn = document.getElementById('confirm-modal-ok');
    const cancelBtn = document.getElementById('confirm-modal-cancel');

    titleEl.textContent = title;
    bodyEl.textContent = details;
    okBtn.textContent = confirmLabel;
    backdrop.style.display = 'flex';

    const cleanup = (accepted) => {
      backdrop.style.display = 'none';
      okBtn.onclick = null;
      cancelBtn.onclick = null;
      resolve(accepted);
    };

    okBtn.onclick = () => cleanup(true);
    cancelBtn.onclick = () => cleanup(false);
  });
}

function setWorkspaceAuthUI(state, user = null, notice = null) {
  const loadingEl = document.getElementById('workspace-loading');
  const signedOutEl = document.getElementById('workspace-signed-out');
  const signedInEl = document.getElementById('workspace-signed-in');
  const noticeEl = document.getElementById('workspace-auth-notice');
  const emailEl = document.getElementById('workspace-user-email');

  if (loadingEl) loadingEl.style.display = state === 'checking' ? 'block' : 'none';
  if (signedOutEl) signedOutEl.style.display = state === 'signed_out' ? 'block' : 'none';
  if (signedInEl) signedInEl.style.display = state === 'signed_in' ? 'block' : 'none';

  if (noticeEl) {
    if (notice) {
      noticeEl.textContent = notice;
      noticeEl.style.display = 'block';
    } else {
      noticeEl.style.display = 'none';
    }
  }

  if (state === 'signed_in' && user) {
    if (emailEl) emailEl.textContent = user.email || user.displayName || 'Connected';
    if (workspaceStatusPill) {
      workspaceStatusPill.textContent = `Google: ${user.email ? user.email.split('@')[0] : 'Connected'}`;
      workspaceStatusPill.className = 'status-badge status-ok clickable-badge';
    }
  } else if (state === 'signed_out') {
    if (workspaceStatusPill) {
      workspaceStatusPill.textContent = 'Google: Sign In';
      workspaceStatusPill.className = 'status-badge status-warn clickable-badge';
    }
  }
}

async function loadCalendarEvents() {
  const listEl = document.getElementById('calendar-events-list');
  const statusEl = document.getElementById('calendar-events-status');
  if (!listEl || !statusEl) return;

  statusEl.textContent = 'Loading upcoming Google Calendar events...';
  listEl.innerHTML = '';

  const res = await fetch('/api/workspace/calendar/events', {
    headers: getWorkspaceHeaders(),
  });
  const data = await res.json();

  if (res.status === 401) {
    setWorkspaceAuthUI('signed_out', null, 'Your Google session expired. Please sign in again.');
    return;
  }
  if (!res.ok || !data.ok) {
    statusEl.textContent = `⚠️ ${data.message || data.error || 'Could not load calendar events.'}`;
    return;
  }

  const events = data.events || [];
  if (!events.length) {
    statusEl.textContent = 'No upcoming events scheduled on your primary Google Calendar.';
    return;
  }

  statusEl.textContent = `Showing ${events.length} upcoming event(s):`;
  for (const ev of events) {
    const li = document.createElement('li');
    li.className = 'item-row';
    const left = document.createElement('div');
    const when = ev.start ? new Date(ev.start).toLocaleString() : 'All day';
    left.textContent = `📅 ${ev.summary} — ${when}`;
    li.appendChild(left);

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'btn-danger';
    delBtn.textContent = 'Delete';
    delBtn.onclick = async () => {
      const ok = await showConfirmModal(
        'Delete Google Calendar Event?',
        `Are you sure you want to permanently delete "${ev.summary}" (${when}) from your Google Calendar?`,
        'Delete Event'
      );
      if (!ok) return;
      const delRes = await fetch(`/api/workspace/calendar/events/${encodeURIComponent(ev.id)}`, {
        method: 'DELETE',
        headers: getWorkspaceHeaders(),
      });
      if (delRes.status === 401) {
        setWorkspaceAuthUI('signed_out', null, 'Your Google session expired. Please sign in again.');
        return;
      }
      void loadCalendarEvents();
    };
    li.appendChild(delBtn);
    listEl.appendChild(li);
  }
}

if (workspaceStatusPill) {
  workspaceStatusPill.addEventListener('click', () => {
    const wsBtn = document.querySelector('.tab-btn[data-tab="workspace"]');
    if (wsBtn) wsBtn.click();
  });
}

const googleSignInBtn = document.getElementById('google-signin-btn');
if (googleSignInBtn) {
  googleSignInBtn.addEventListener('click', async () => {
    googleSignInBtn.disabled = true;
    setWorkspaceAuthUI('signed_out', null, null);
    try {
      const res = await workspaceAuth.googleSignIn();
      if (res) {
        setWorkspaceAuthUI('signed_in', res.user);
        void loadCalendarEvents();
      }
    } catch (err) {
      setWorkspaceAuthUI(
        'signed_out',
        null,
        'Sign-in was cancelled or blocked. Please allow pop-ups and try again.'
      );
      console.error('Google Sign-In error:', err);
    } finally {
      googleSignInBtn.disabled = false;
    }
  });
}

const googleSignOutBtn = document.getElementById('google-signout-btn');
if (googleSignOutBtn) {
  googleSignOutBtn.addEventListener('click', async () => {
    await workspaceAuth.logout();
    setWorkspaceAuthUI('signed_out');
  });
}

const calRefreshBtn = document.getElementById('cal-refresh-btn');
if (calRefreshBtn) {
  calRefreshBtn.addEventListener('click', () => void loadCalendarEvents());
}

const gmailForm = document.getElementById('gmail-send-form');
if (gmailForm) {
  gmailForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const to = document.getElementById('gmail-to').value.trim();
    const subject = document.getElementById('gmail-subject').value.trim();
    const body = document.getElementById('gmail-body').value.trim();
    const feedback = document.getElementById('gmail-feedback');

    const confirmed = await showConfirmModal(
      'Send Gmail Message?',
      `To: ${to}\nSubject: ${subject}\n\n${body}`,
      'Send Email'
    );
    if (!confirmed) return;

    feedback.textContent = '⏳ Sending email via Gmail...';
    const res = await fetch('/api/workspace/gmail/send', {
      method: 'POST',
      headers: getWorkspaceHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ to, subject, body }),
    });
    const data = await res.json();
    if (res.status === 401) {
      setWorkspaceAuthUI('signed_out', null, 'Your Google session expired. Please sign in again.');
      return;
    }
    feedback.textContent = data.ok ? `✅ ${data.message}` : `❌ ${data.message || data.error}`;
    if (data.ok) {
      gmailForm.reset();
    }
  });
}

const calForm = document.getElementById('calendar-add-form');
if (calForm) {
  calForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const summary = document.getElementById('cal-title').value.trim();
    const startRaw = document.getElementById('cal-start').value;
    const description = document.getElementById('cal-desc').value.trim();
    const feedback = document.getElementById('cal-feedback');

    const startDate = new Date(startRaw);
    const endDate = new Date(startDate.getTime() + 30 * 60 * 1000);
    const confirmed = await showConfirmModal(
      'Add Google Calendar Reminder?',
      `Title: ${summary}\nWhen: ${startDate.toLocaleString()}\n${description ? `Notes: ${description}` : ''}`,
      'Add to Calendar'
    );
    if (!confirmed) return;

    feedback.textContent = '⏳ Adding event to Google Calendar...';
    const res = await fetch('/api/workspace/calendar/events', {
      method: 'POST',
      headers: getWorkspaceHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        summary,
        description,
        startIso: startDate.toISOString(),
        endIso: endDate.toISOString(),
      }),
    });
    const data = await res.json();
    if (res.status === 401) {
      setWorkspaceAuthUI('signed_out', null, 'Your Google session expired. Please sign in again.');
      return;
    }
    feedback.textContent = data.ok ? `✅ ${data.message}` : `❌ ${data.message || data.error}`;
    if (data.ok) {
      calForm.reset();
      void loadCalendarEvents();
    }
  });
}

// Initial boot
appendMessage(
  'assistant',
  'Aria online. Press Ctrl + Alt (or click the Dynamic Island) for voice commands. Connect your Windows PC in "Telegram & System" for full laptop app/Spotify/YouTube/WhatsApp control, and sign in with Google in "Gmail & Calendar" to send emails and add calendar reminders.'
);
setWorkspaceAuthUI('checking');
void workspaceAuth.initAuth(
  (user) => {
    setWorkspaceAuthUI('signed_in', user);
    void loadCalendarEvents();
  },
  () => {
    setWorkspaceAuthUI('signed_out');
  }
);
void loadStatus();
void loadMemory();
setInterval(() => void refreshBridgeStatus(), 12000);
