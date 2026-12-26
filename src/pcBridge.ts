// Outbound HTTPS Windows PC Bridge relay for Aria AI Assistant.
// Allows Aria running in the cloud container to control the user's real Windows desktop
// AND query their local Ollama (qwen2.5:7b) without port forwarding or ngrok.

import crypto from 'node:crypto';

export type BridgeJobType = 'desktop_action' | 'ollama_chat' | 'janitor_exec';

export interface BridgeJob {
  id: string;
  type: BridgeJobType;
  payload: Record<string, unknown>;
  createdAt: number;
}

export interface BridgeJobResult {
  ok: boolean;
  output?: string;
  text?: string;
  screenshotBase64?: string;
  error?: string;
}

export interface BridgeStatus {
  connected: boolean;
  hostname: string | null;
  platform: string | null;
  username: string | null;
  ollamaAvailable: boolean;
  ollamaModels: string[];
  lastHeartbeatAt: string | null;
  jobsCompleted: number;
}

const BRIDGE_SECRET: string =
  (process.env.BRIDGE_SECRET || '').trim() || crypto.randomBytes(24).toString('hex');

const HEARTBEAT_TTL_MS = 28_000;

const bridgeState = {
  hostname: null as string | null,
  platform: null as string | null,
  username: null as string | null,
  ollamaAvailable: false,
  ollamaModels: [] as string[],
  lastHeartbeatMs: 0,
  lastHeartbeatAt: null as string | null,
  jobsCompleted: 0,
};

const jobQueue: BridgeJob[] = [];
const pendingJobs = new Map<
  string,
  {
    resolve: (result: BridgeJobResult) => void;
    timer: ReturnType<typeof setTimeout>;
  }
>();

let pollWaiter: {
  resolve: (job: BridgeJob | null) => void;
  timer: ReturnType<typeof setTimeout>;
} | null = null;

export function getBridgeToken(): string {
  return BRIDGE_SECRET;
}

export function verifyBridgeToken(candidate: unknown): boolean {
  if (typeof candidate !== 'string' || !candidate) return false;
  const a = Buffer.from(candidate, 'utf8');
  const b = Buffer.from(BRIDGE_SECRET, 'utf8');
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

export function recordHeartbeat(info?: {
  hostname?: string;
  platform?: string;
  username?: string;
  ollamaAvailable?: boolean;
  ollamaModels?: string[];
}): BridgeStatus {
  bridgeState.lastHeartbeatMs = Date.now();
  bridgeState.lastHeartbeatAt = new Date().toISOString();
  if (info?.hostname) bridgeState.hostname = String(info.hostname).slice(0, 120);
  if (info?.platform) bridgeState.platform = String(info.platform).slice(0, 40);
  if (info?.username) bridgeState.username = String(info.username).slice(0, 120);
  if (typeof info?.ollamaAvailable === 'boolean') {
    bridgeState.ollamaAvailable = info.ollamaAvailable;
  }
  if (Array.isArray(info?.ollamaModels)) {
    bridgeState.ollamaModels = info.ollamaModels.map((m) => String(m)).slice(0, 40);
  }
  return getBridgeStatus();
}

export function isBridgeConnected(): boolean {
  return bridgeState.lastHeartbeatMs > 0 && Date.now() - bridgeState.lastHeartbeatMs < HEARTBEAT_TTL_MS;
}

export function getBridgeStatus(): BridgeStatus {
  const connected = isBridgeConnected();
  return {
    connected,
    hostname: bridgeState.hostname,
    platform: bridgeState.platform,
    username: bridgeState.username,
    ollamaAvailable: connected ? bridgeState.ollamaAvailable : false,
    ollamaModels: connected ? bridgeState.ollamaModels : [],
    lastHeartbeatAt: bridgeState.lastHeartbeatAt,
    jobsCompleted: bridgeState.jobsCompleted,
  };
}

export function waitForNextJob(waitMs = 15_000): Promise<BridgeJob | null> {
  // Polling itself proves the bridge is still alive
  bridgeState.lastHeartbeatMs = Date.now();
  bridgeState.lastHeartbeatAt = new Date().toISOString();

  if (jobQueue.length > 0) {
    return Promise.resolve(jobQueue.shift() || null);
  }

  // Cancel any older superseded poll waiter
  if (pollWaiter) {
    clearTimeout(pollWaiter.timer);
    pollWaiter.resolve(null);
    pollWaiter = null;
  }

  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      if (pollWaiter && pollWaiter.resolve === resolve) {
        pollWaiter = null;
      }
      resolve(null);
    }, waitMs);

    pollWaiter = { resolve, timer };
  });
}

export function dispatchToBridge(
  type: BridgeJobType,
  payload: Record<string, unknown>,
  timeoutMs = 30_000
): Promise<BridgeJobResult> {
  if (!isBridgeConnected()) {
    return Promise.resolve({
      ok: false,
      error: 'Windows PC Bridge is not connected.',
    });
  }

  const job: BridgeJob = {
    id: crypto.randomUUID(),
    type,
    payload,
    createdAt: Date.now(),
  };

  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      pendingJobs.delete(job.id);
      resolve({
        ok: false,
        error: `PC Bridge timed out after ${Math.round(timeoutMs / 1000)}s waiting for response.`,
      });
    }, timeoutMs);

    pendingJobs.set(job.id, { resolve, timer });

    if (pollWaiter) {
      const waiter = pollWaiter;
      pollWaiter = null;
      clearTimeout(waiter.timer);
      waiter.resolve(job);
    } else {
      jobQueue.push(job);
    }
  });
}

export function completeJob(jobId: string, result: BridgeJobResult): boolean {
  bridgeState.lastHeartbeatMs = Date.now();
  bridgeState.lastHeartbeatAt = new Date().toISOString();

  const entry = pendingJobs.get(jobId);
  if (!entry) return false;
  pendingJobs.delete(jobId);
  clearTimeout(entry.timer);
  bridgeState.jobsCompleted += 1;
  entry.resolve(result);
  return true;
}

export function generateBridgeScript(serverOrigin: string, token: string): string {
  const cleanOrigin = serverOrigin.replace(/\/+$/, '');
  return `#!/usr/bin/env node
// Aria Windows PC Bridge — Zero-dependency desktop + local Ollama relay
// Run on your Windows PC:  node pc-bridge.mjs
// Connects outbound over HTTPS (no port forwarding, no ngrok, no npm install).

import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';

const execFileAsync = promisify(execFile);

const SERVER_URL = ${JSON.stringify(cleanOrigin)};
const BRIDGE_TOKEN = ${JSON.stringify(token)};
const OLLAMA_URL = (process.env.OLLAMA_BASE_URL || 'http://127.0.0.1:11434').replace(/\\/+$/, '');

const HEADERS = {
  'Content-Type': 'application/json',
  'x-bridge-token': BRIDGE_TOKEN,
};

let cachedOllama = { available: false, models: [] };

function psEscape(str) {
  return String(str ?? '').replace(/'/g, "''");
}

async function runPowerShell(script, timeoutMs = 25000) {
  const { stdout, stderr } = await execFileAsync(
    'powershell.exe',
    ['-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', script],
    { timeout: timeoutMs, windowsHide: true, maxBuffer: 10 * 1024 * 1024 }
  );
  return (stdout || stderr || '').trim();
}

function resolveUserPath(target) {
  const home = os.homedir();
  const raw = String(target || '').trim().replace(/^["'\`]|["'\`]$/g, '');
  if (!raw || ['.', 'default', 'null', 'none'].includes(raw.toLowerCase())) {
    return path.join(home, 'Desktop');
  }
  const lower = raw.toLowerCase();
  if (lower === 'desktop' || lower.startsWith('desktop/') || lower.startsWith('desktop\\\\')) {
    const rest = raw.slice('desktop'.length).replace(/^[\\\\/]+/, '');
    return rest ? path.join(home, 'Desktop', rest) : path.join(home, 'Desktop');
  }
  if (lower === 'downloads' || lower.startsWith('downloads/') || lower.startsWith('downloads\\\\')) {
    const rest = raw.slice('downloads'.length).replace(/^[\\\\/]+/, '');
    return rest ? path.join(home, 'Downloads', rest) : path.join(home, 'Downloads');
  }
  if (lower === 'documents' || lower.startsWith('documents/') || lower.startsWith('documents\\\\')) {
    const rest = raw.slice('documents'.length).replace(/^[\\\\/]+/, '');
    return rest ? path.join(home, 'Documents', rest) : path.join(home, 'Documents');
  }
  if (path.isAbsolute(raw)) return raw;
  return path.join(home, 'Desktop', raw);
}

async function probeOllama() {
  try {
    const res = await fetch(\`\${OLLAMA_URL}/api/tags\`, { signal: AbortSignal.timeout(2500) });
    if (!res.ok) {
      cachedOllama = { available: false, models: [] };
      return cachedOllama;
    }
    const data = await res.json();
    const models = Array.isArray(data.models) ? data.models.map((m) => m.name).filter(Boolean) : [];
    cachedOllama = { available: true, models };
    return cachedOllama;
  } catch {
    cachedOllama = { available: false, models: [] };
    return cachedOllama;
  }
}

async function sendHeartbeat() {
  const ollama = await probeOllama();
  const userInfo = (() => {
    try { return os.userInfo().username; } catch { return 'user'; }
  })();
  const res = await fetch(\`\${SERVER_URL}/api/bridge/heartbeat\`, {
    method: 'POST',
    headers: HEADERS,
    body: JSON.stringify({
      hostname: os.hostname(),
      platform: process.platform,
      username: userInfo,
      ollamaAvailable: ollama.available,
      ollamaModels: ollama.models,
    }),
    signal: AbortSignal.timeout(10000),
  });
  if (!res.ok) {
    throw new Error(\`Heartbeat rejected (HTTP \${res.status}). Re-download pc-bridge.mjs if server restarted.\`);
  }
}

async function resolveFirstYouTubeVideoUrl(query) {
  const searchUrl = \`https://www.youtube.com/results?search_query=\${encodeURIComponent(query)}\`;
  try {
    const res = await fetch(searchUrl, {
      headers: { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)' },
      signal: AbortSignal.timeout(6000),
    });
    const html = await res.text();
    const match = html.match(/"videoId":"([a-zA-Z0-9_-]{11})"/);
    if (match && match[1]) {
      return \`https://www.youtube.com/watch?v=\${match[1]}\`;
    }
  } catch {
    // fallback to search results page
  }
  return searchUrl;
}

async function executeDesktopTask(task) {
  const action = String(task.action || '');
  const cmd = String(task.command || '').trim();

  try {
    if (action === 'open_app') {
      const app = cmd.toLowerCase();
      const map = {
        whatsapp: 'whatsapp:',
        spotify: 'spotify:',
        calc: 'calc.exe',
        calculator: 'calc.exe',
        notepad: 'notepad.exe',
        code: 'code',
        vscode: 'code',
        'vs code': 'code',
        settings: 'ms-settings:',
        camera: 'microsoft.windows.camera:',
        photos: 'ms-photos:',
        paint: 'mspaint.exe',
        terminal: 'wt.exe',
        'windows terminal': 'wt.exe',
        cmd: 'cmd.exe',
        'command prompt': 'cmd.exe',
        powershell: 'powershell.exe',
        chrome: 'chrome.exe',
        'google chrome': 'chrome.exe',
        edge: 'msedge.exe',
        'microsoft edge': 'msedge.exe',
        brave: 'brave.exe',
        firefox: 'firefox.exe',
        opera: 'opera.exe',
        explorer: 'explorer.exe',
        'file explorer': 'explorer.exe',
        discord: 'discord:',
        obsidian: 'obsidian:',
        taskmgr: 'taskmgr.exe',
        'task manager': 'taskmgr.exe',
        'control panel': 'control.exe',
        'snipping tool': 'ms-screenclip:',
        store: 'ms-windows-store:',
        'microsoft store': 'ms-windows-store:',
        clock: 'ms-clock:',
        word: 'winword.exe',
        excel: 'excel.exe',
        powerpoint: 'powerpnt.exe',
        outlook: 'outlook.exe',
        vlc: 'vlc.exe',
        steam: 'steam://open/main',
        telegram: 'tg://',
      };
      const direct = map[app];
      if (direct) {
        try {
          await runPowerShell(\`Start-Process '\${psEscape(direct)}'\`);
          return { ok: true, output: \`🚀 Launched '\${cmd}' on \${os.hostname()}.\` };
        } catch {
          // fall through to universal Start Menu / UWP search
        }
      }

      const launched = await runPowerShell(\`
        $q = '\${psEscape(cmd)}'.Trim();
        $ql = $q.ToLower();
        $app = Get-StartApps | Where-Object { $_.Name -ieq $q } | Select-Object -First 1;
        if (-not $app) { $app = Get-StartApps | Where-Object { $_.Name.ToLower().Contains($ql) } | Select-Object -First 1 };
        if ($app) {
          Start-Process explorer.exe "shell:AppsFolder\\\\$($app.AppID)";
          Write-Output "STARTAPP:$($app.Name)";
          exit 0;
        }
        $lnk = Get-ChildItem -Path "$env:APPDATA\\\\Microsoft\\\\Windows\\\\Start Menu\\\\Programs","$env:ProgramData\\\\Microsoft\\\\Windows\\\\Start Menu\\\\Programs" -Filter "*.lnk" -Recurse -ErrorAction SilentlyContinue |
          Where-Object { $_.BaseName.ToLower().Contains($ql) } | Select-Object -First 1;
        if ($lnk) {
          Start-Process $lnk.FullName;
          Write-Output "SHORTCUT:$($lnk.BaseName)";
          exit 0;
        }
        Start-Process '\${psEscape(cmd)}';
        Write-Output "DIRECT:$q";
      \`);
      const label = launched.replace(/^(STARTAPP|SHORTCUT|DIRECT):/, '') || cmd;
      return { ok: true, output: \`🚀 Launched '\${label}' on \${os.hostname()}.\` };
    }

    if (action === 'close_window') {
      const q = cmd.toLowerCase();
      const out = await runPowerShell(\`
        $q = '\${psEscape(q)}';
        $procs = Get-Process | Where-Object { $_.MainWindowTitle -and ($_.ProcessName.ToLower().Contains($q) -or $_.MainWindowTitle.ToLower().Contains($q)) };
        $closed = @();
        foreach ($p in $procs) { $null = $p.CloseMainWindow(); $closed += $p.MainWindowTitle };
        if ($closed.Count -gt 0) { "Closed: " + ($closed -join ", ") } else { "No matching window found for $q" }
      \`);
      return { ok: true, output: \`🛑 \${out}\` };
    }

    if (action === 'minimize_all') {
      await runPowerShell('(New-Object -ComObject Shell.Application).MinimizeAll()');
      return { ok: true, output: '🖥️ Minimized all windows / showed desktop.' };
    }

    if (action === 'list_windows') {
      const out = await runPowerShell(
        "Get-Process | Where-Object { $_.MainWindowTitle -ne '' } | Select-Object -ExpandProperty MainWindowTitle"
      );
      const lines = out.split(/\\r?\\n/).map((l) => l.trim()).filter(Boolean).slice(0, 25);
      return {
        ok: true,
        output: lines.length ? '🪟 Active Windows:\\n' + lines.map((l) => \`• \${l}\`).join('\\n') : 'No active windows found.',
      };
    }

    if (action === 'take_screenshot') {
      const shotPath = path.join(os.tmpdir(), \`aria_shot_\${Date.now()}.png\`);
      await runPowerShell(\`
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
        $bmp = New-Object System.Drawing.Bitmap $bounds.Width, $bounds.Height
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
        $bmp.Save('\${psEscape(shotPath)}', [System.Drawing.Imaging.ImageFormat]::Png)
        $g.Dispose()
        $bmp.Dispose()
      \`);
      const buf = await fs.readFile(shotPath);
      await fs.unlink(shotPath).catch(() => {});
      return {
        ok: true,
        output: \`📸 Screenshot captured from \${os.hostname()}.\`,
        screenshotBase64: buf.toString('base64'),
      };
    }

    if (action === 'volume_control') {
      const sub = cmd.toLowerCase();
      if (sub === 'mute' || sub === 'unmute') {
        await runPowerShell('(New-Object -ComObject WScript.Shell).SendKeys([char]173)');
        return { ok: true, output: sub === 'mute' ? '🔇 Toggled mute.' : '🔊 Toggled unmute.' };
      }
      if (sub === 'up') {
        await runPowerShell('$w = New-Object -ComObject WScript.Shell; 1..5 | ForEach-Object { $w.SendKeys([char]175) }');
        return { ok: true, output: '🔊 Volume increased.' };
      }
      if (sub === 'down') {
        await runPowerShell('$w = New-Object -ComObject WScript.Shell; 1..5 | ForEach-Object { $w.SendKeys([char]174) }');
        return { ok: true, output: '🔉 Volume decreased.' };
      }
      const levelMatch = String(task.summary || cmd).match(/\\d+/);
      const level = levelMatch ? Math.max(0, Math.min(100, Number(levelMatch[0]))) : 50;
      const steps = Math.round(level / 2);
      await runPowerShell(
        \`$w = New-Object -ComObject WScript.Shell; 1..50 | ForEach-Object { $w.SendKeys([char]174) }; 1..\${steps} | ForEach-Object { $w.SendKeys([char]175) }\`
      );
      return { ok: true, output: \`🔊 Volume set to ~\${level}%.\` };
    }

    if (action === 'media_control') {
      const keyMap = { play: 179, pause: 179, toggle: 179, next: 176, prev: 177, previous: 177, stop: 178 };
      const code = keyMap[cmd.toLowerCase()] ?? 179;
      await runPowerShell(\`(New-Object -ComObject WScript.Shell).SendKeys([char]\${code})\`);
      return { ok: true, output: \`⏯ Media control sent: \${cmd || 'toggle'}\` };
    }

    if (action === 'play_youtube') {
      const url = cmd ? await resolveFirstYouTubeVideoUrl(cmd) : 'https://www.youtube.com';
      await runPowerShell(\`Start-Process '\${psEscape(url)}'\`);
      return { ok: true, output: cmd ? \`▶️ Playing '\${cmd}' on YouTube:\\n\${url}\` : '▶️ Opened YouTube.' };
    }

    if (action === 'youtube_control') {
      const sub = cmd.toLowerCase();
      const keySeq =
        sub === 'next' ? '+n'
        : sub === 'previous' || sub === 'prev' ? '+p'
        : sub === 'fullscreen' ? 'f'
        : sub === 'mute' ? 'm'
        : sub === 'forward' ? 'l'
        : sub === 'rewind' ? 'j'
        : sub === 'captions' ? 'c'
        : 'k';
      await runPowerShell(\`
        $ws = New-Object -ComObject WScript.Shell;
        $yt = Get-Process | Where-Object { $_.MainWindowTitle -like '*YouTube*' } | Select-Object -First 1;
        if ($yt) { $null = $ws.AppActivate($yt.Id); Start-Sleep -Milliseconds 250 };
        $ws.SendKeys('\${psEscape(keySeq)}');
      \`);
      return { ok: true, output: \`📺 YouTube control sent: \${sub || 'toggle'}\` };
    }

    if (action === 'play_spotify') {
      const uri = cmd ? \`spotify:search:\${encodeURIComponent(cmd)}\` : 'spotify:';
      await runPowerShell(\`
        Start-Process '\${psEscape(uri)}';
        Start-Sleep -Milliseconds 1800;
        $ws = New-Object -ComObject WScript.Shell;
        $sp = Get-Process -Name Spotify -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle } | Select-Object -First 1;
        if ($sp) { $null = $ws.AppActivate($sp.Id) };
        if (-not '\${psEscape(cmd)}') { $ws.SendKeys([char]179) };
      \`);
      return { ok: true, output: cmd ? \`🎵 Opened Spotify for '\${cmd}'.\` : '🎵 Opened Spotify and resumed playback.' };
    }

    if (action === 'whatsapp_message') {
      const contact = cmd;
      const body = String(task.file_content || '').trim();
      const digits = contact.replace(/\\D/g, '');
      if (digits.length >= 8) {
        const uri = \`whatsapp://send?phone=\${digits}&text=\${encodeURIComponent(body)}\`;
        await runPowerShell(\`
          Start-Process '\${psEscape(uri)}';
          Start-Sleep -Milliseconds 2200;
          (New-Object -ComObject WScript.Shell).SendKeys('{ENTER}');
        \`);
        return { ok: true, output: \`📱 Sent WhatsApp message to \${contact}.\` };
      }
      await runPowerShell(\`
        Start-Process 'whatsapp:';
        Start-Sleep -Milliseconds 2000;
        $ws = New-Object -ComObject WScript.Shell;
        Set-Clipboard -Value '\${psEscape(contact)}';
        $ws.SendKeys('^f');
        Start-Sleep -Milliseconds 400;
        $ws.SendKeys('^v');
        Start-Sleep -Milliseconds 900;
        $ws.SendKeys('{DOWN}');
        Start-Sleep -Milliseconds 250;
        $ws.SendKeys('{ENTER}');
        Start-Sleep -Milliseconds 500;
        Set-Clipboard -Value '\${psEscape(body)}';
        $ws.SendKeys('^v');
        Start-Sleep -Milliseconds 300;
        $ws.SendKeys('{ENTER}');
      \`);
      return { ok: true, output: \`📱 Sent WhatsApp message to '\${contact}': "\${body}"\` };
    }

    if (action === 'list_files') {
      const dir = resolveUserPath(task.target_path || cmd);
      const entries = await fs.readdir(dir);
      return {
        ok: true,
        output: \`📁 Items in \${dir}:\\n\` + (entries.length ? entries.slice(0, 45).map((e) => \`• \${e}\`).join('\\n') : '(empty)'),
      };
    }

    if (action === 'create_file_folder') {
      let baseDir = resolveUserPath(task.target_path);
      if (task.folder_name) baseDir = path.join(baseDir, String(task.folder_name).trim());
      await fs.mkdir(baseDir, { recursive: true });
      if (task.file_name) {
        const filePath = path.join(baseDir, String(task.file_name).trim());
        await fs.writeFile(filePath, String(task.file_content || ''), 'utf8');
        return { ok: true, output: \`📄 Created file: \${filePath}\` };
      }
      return { ok: true, output: \`📁 Created folder: \${baseDir}\` };
    }

    if (action === 'delete_file' || action === 'delete_folder') {
      const target = resolveUserPath(task.target_path || task.folder_name || task.file_name || cmd);
      await fs.rm(target, { recursive: true, force: true });
      return { ok: true, output: \`🗑️ Deleted: \${target}\` };
    }

    if (action === 'create_zip') {
      const src = resolveUserPath(task.target_path || cmd);
      const destName = String(task.file_name || \`\${path.basename(src)}.zip\`).replace(/\\.zip$/i, '') + '.zip';
      const dest = path.join(os.homedir(), 'Desktop', destName);
      await runPowerShell(\`Compress-Archive -Path '\${psEscape(src)}' -DestinationPath '\${psEscape(dest)}' -Force\`);
      return { ok: true, output: \`📦 Archive created: \${dest}\` };
    }

    if (action === 'convert_to_pdf') {
      const src = resolveUserPath(task.target_path || cmd);
      const dest = src.replace(/\\.[^.]+$/, '') + '.pdf';
      await runPowerShell(\`
        $word = New-Object -ComObject Word.Application;
        $word.Visible = $false;
        $doc = $word.Documents.Open('\${psEscape(src)}');
        $doc.SaveAs([ref]'\${psEscape(dest)}', [ref]17);
        $doc.Close();
        $word.Quit();
      \`);
      return { ok: true, output: \`📄 Converted to PDF: \${dest}\` };
    }

    if (action === 'gui_type') {
      await runPowerShell(\`(New-Object -ComObject WScript.Shell).SendKeys('\${psEscape(cmd)}')\`);
      return { ok: true, output: \`⌨️ Typed: "\${cmd.slice(0, 60)}"\` };
    }

    if (action === 'gui_click') {
      const nums = cmd.match(/\\d+/g);
      if (nums && nums.length >= 2) {
        const x = Number(nums[0]);
        const y = Number(nums[1]);
        await runPowerShell(\`
          Add-Type -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y); [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, uint dx, uint dy, uint dwData, int dwExtraInfo);' -Name U32 -Namespace W32;
          [W32.U32]::SetCursorPos(\${x}, \${y});
          [W32.U32]::mouse_event(0x0002, 0, 0, 0, 0);
          [W32.U32]::mouse_event(0x0004, 0, 0, 0, 0);
        \`);
        return { ok: true, output: \`🖱️ Clicked at (\${x}, \${y}).\` };
      }
      return { ok: false, output: '🖱️ Provide x, y coordinates for gui_click (e.g. "click 500 300").' };
    }

    if (action === 'web_search') {
      const url = /^https?:\\/\\//i.test(cmd)
        ? cmd
        : \`https://www.google.com/search?q=\${encodeURIComponent(cmd)}\`;
      await runPowerShell(\`Start-Process '\${psEscape(url)}'\`);
      return { ok: true, output: \`🌐 Opened browser for '\${cmd}' on \${os.hostname()}.\` };
    }

    if (action === 'dev_task') {
      const target = resolveUserPath(task.target_path || cmd || '.');
      await runPowerShell(\`Start-Process code -ArgumentList '\${psEscape(target)}'\`);
      return { ok: true, output: \`💻 Opened VS Code at \${target}\` };
    }

    return { ok: false, output: \`Unsupported desktop action: \${action}\` };
  } catch (err) {
    return {
      ok: false,
      output: \`❌ PC execution error: \${err instanceof Error ? err.message : String(err)}\`,
    };
  }
}

async function executeOllamaChat(payload) {
  const ollama = await probeOllama();
  if (!ollama.available) {
    return { ok: false, error: \`Local Ollama is not running at \${OLLAMA_URL}.\` };
  }

  let requestedModel = String(payload.model || 'qwen2.5:7b');
  if (ollama.models.length > 0 && !ollama.models.includes(requestedModel)) {
    const match7b = ollama.models.find((m) => m.toLowerCase().includes('qwen2.5:7b') || m.toLowerCase().includes('7b'));
    requestedModel = match7b || ollama.models[0];
  }

  try {
    const resp = await fetch(\`\${OLLAMA_URL}/api/chat\`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: requestedModel,
        messages: payload.messages || [],
        stream: false,
        options: { num_ctx: 4096, temperature: 0.1 },
      }),
      signal: AbortSignal.timeout(45000),
    });
    if (!resp.ok) {
      return { ok: false, error: \`Ollama HTTP \${resp.status}\` };
    }
    const data = await resp.json();
    const text = data?.message?.content;
    if (!text) return { ok: false, error: 'Empty response from Ollama.' };
    return { ok: true, text, output: requestedModel };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

async function executeJanitorCommand(payload) {
  const psCmd = String(payload.psCommand || '').trim();
  if (!psCmd) return { ok: false, output: 'Missing PowerShell command.' };
  try {
    const out = await runPowerShell(psCmd, 30000);
    return { ok: true, output: out || 'Completed cleanly.' };
  } catch (err) {
    return { ok: false, output: err instanceof Error ? err.message : String(err) };
  }
}

async function handleJob(job) {
  console.log(\`[Aria PC Bridge] Running job \${job.type} (\${job.id.slice(0, 8)})...\`);
  let result;
  if (job.type === 'desktop_action') {
    result = await executeDesktopTask(job.payload.task || {});
  } else if (job.type === 'ollama_chat') {
    result = await executeOllamaChat(job.payload || {});
  } else if (job.type === 'janitor_exec') {
    result = await executeJanitorCommand(job.payload || {});
  } else {
    result = { ok: false, error: \`Unknown job type: \${job.type}\` };
  }

  await fetch(\`\${SERVER_URL}/api/bridge/result\`, {
    method: 'POST',
    headers: HEADERS,
    body: JSON.stringify({ jobId: job.id, result }),
    signal: AbortSignal.timeout(15000),
  });
}

async function main() {
  console.log('===============================================');
  console.log('  Aria Windows PC Bridge Starting...');
  console.log(\`  Host: \${os.hostname()} (\${process.platform})\`);
  console.log(\`  Server: \${SERVER_URL}\`);
  console.log('===============================================');

  const ollama = await probeOllama();
  if (ollama.available) {
    console.log(\`[Ollama] Detected at \${OLLAMA_URL} — models: \${ollama.models.join(', ') || 'none'}\`);
  } else {
    console.log(\`[Ollama] Not detected at \${OLLAMA_URL} (desktop commands still work!)\`);
  }

  await sendHeartbeat();
  console.log('[Aria PC Bridge] Connected! Waiting for commands from Telegram & Web Console...');

  setInterval(() => {
    sendHeartbeat().catch((e) => console.error('[Heartbeat]', e.message));
  }, 15000);

  while (true) {
    try {
      const res = await fetch(\`\${SERVER_URL}/api/bridge/poll\`, {
        method: 'GET',
        headers: HEADERS,
        signal: AbortSignal.timeout(25000),
      });
      if (res.status === 401 || res.status === 403) {
        console.error('[Aria PC Bridge] Pairing token expired (server restarted). Re-download pc-bridge.mjs from Aria Web Console.');
        await new Promise((r) => setTimeout(r, 8000));
        continue;
      }
      if (!res.ok) {
        await new Promise((r) => setTimeout(r, 3000));
        continue;
      }
      const data = await res.json();
      if (data?.job) {
        await handleJob(data.job);
      }
    } catch (err) {
      console.error('[Poll]', err instanceof Error ? err.message : String(err));
      await new Promise((r) => setTimeout(r, 3000));
    }
  }
}

main().catch((err) => {
  console.error('[Fatal]', err instanceof Error ? err.message : String(err));
  process.exit(1);
});
`;
}
