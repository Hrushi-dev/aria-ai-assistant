// Native Windows desktop executor (runs directly when Aria runs on Windows,
// and mirrors the exact action handlers embedded in the downloadable pc-bridge.mjs agent).

import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import type { AriaTask } from './intentParser.ts';

const execFileAsync = promisify(execFile);

export interface DesktopExecutionResult {
  ok: boolean;
  output: string;
  screenshotBase64?: string;
}

function psEscape(str: string): string {
  return String(str ?? '').replace(/'/g, "''");
}

async function runPowerShell(script: string, timeoutMs = 25000): Promise<string> {
  const { stdout, stderr } = await execFileAsync(
    'powershell.exe',
    ['-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', script],
    { timeout: timeoutMs, windowsHide: true, maxBuffer: 10 * 1024 * 1024 }
  );
  return (stdout || stderr || '').trim();
}

function resolveUserPath(target?: string | null): string {
  const home = os.homedir();
  const raw = (target || '').trim().replace(/^["'`]|["'`]$/g, '');
  if (!raw || ['.', 'default', 'null', 'none'].includes(raw.toLowerCase())) {
    return path.join(home, 'Desktop');
  }
  const lower = raw.toLowerCase();
  if (lower === 'desktop' || lower.startsWith('desktop/') || lower.startsWith('desktop\\')) {
    const rest = raw.slice('desktop'.length).replace(/^[\\/]+/, '');
    return rest ? path.join(home, 'Desktop', rest) : path.join(home, 'Desktop');
  }
  if (lower === 'downloads' || lower.startsWith('downloads/') || lower.startsWith('downloads\\')) {
    const rest = raw.slice('downloads'.length).replace(/^[\\/]+/, '');
    return rest ? path.join(home, 'Downloads', rest) : path.join(home, 'Downloads');
  }
  if (lower === 'documents' || lower.startsWith('documents/') || lower.startsWith('documents\\')) {
    const rest = raw.slice('documents'.length).replace(/^[\\/]+/, '');
    return rest ? path.join(home, 'Documents', rest) : path.join(home, 'Documents');
  }
  if (path.isAbsolute(raw)) return raw;
  return path.join(home, 'Desktop', raw);
}

async function resolveFirstYouTubeVideoUrl(query: string): Promise<string> {
  const searchUrl = `https://www.youtube.com/results?search_query=${encodeURIComponent(query)}`;
  try {
    const res = await fetch(searchUrl, {
      headers: { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)' },
      signal: AbortSignal.timeout(6000),
    });
    const html = await res.text();
    const match = html.match(/"videoId":"([a-zA-Z0-9_-]{11})"/);
    if (match?.[1]) {
      return `https://www.youtube.com/watch?v=${match[1]}`;
    }
  } catch {
    // fallback to search URL
  }
  return searchUrl;
}

const APP_ALIAS_MAP: Record<string, string> = {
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
  snipping: 'ms-screenclip:',
  'snipping tool': 'ms-screenclip:',
  store: 'ms-windows-store:',
  'microsoft store': 'ms-windows-store:',
  clock: 'ms-clock:',
  mail: 'mailto:',
  word: 'winword.exe',
  excel: 'excel.exe',
  powerpoint: 'powerpnt.exe',
  outlook: 'outlook.exe',
  vlc: 'vlc.exe',
  steam: 'steam://open/main',
  telegram: 'tg://',
};

export async function executeDesktopActionLocally(task: AriaTask): Promise<DesktopExecutionResult> {
  if (process.platform !== 'win32') {
    return { ok: false, output: 'Not running on Windows host.' };
  }

  const action = task.action;
  const cmd = (task.command || '').trim();

  try {
    if (action === 'open_app') {
      const app = cmd.toLowerCase();
      const direct = APP_ALIAS_MAP[app];
      if (direct) {
        try {
          await runPowerShell(`Start-Process '${psEscape(direct)}'`);
          return { ok: true, output: `🚀 Launched '${cmd}' on Windows.` };
        } catch {
          // Fall through to universal Windows Start Menu / UWP launcher
        }
      }

      // Universal Windows App Launcher: searches Start Apps (UWP/Store/Win32), Start Menu shortcuts, and PATH
      const launched = await runPowerShell(`
        $q = '${psEscape(cmd)}'.Trim();
        $ql = $q.ToLower();
        $app = Get-StartApps | Where-Object { $_.Name -ieq $q } | Select-Object -First 1;
        if (-not $app) { $app = Get-StartApps | Where-Object { $_.Name.ToLower().Contains($ql) } | Select-Object -First 1 };
        if ($app) {
          Start-Process explorer.exe "shell:AppsFolder\\$($app.AppID)";
          Write-Output "STARTAPP:$($app.Name)";
          exit 0;
        }
        $lnk = Get-ChildItem -Path "$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs","$env:ProgramData\\Microsoft\\Windows\\Start Menu\\Programs" -Filter "*.lnk" -Recurse -ErrorAction SilentlyContinue |
          Where-Object { $_.BaseName.ToLower().Contains($ql) } | Select-Object -First 1;
        if ($lnk) {
          Start-Process $lnk.FullName;
          Write-Output "SHORTCUT:$($lnk.BaseName)";
          exit 0;
        }
        Start-Process '${psEscape(cmd)}';
        Write-Output "DIRECT:$q";
      `);
      return { ok: true, output: `🚀 Launched '${launched.replace(/^(STARTAPP|SHORTCUT|DIRECT):/, '') || cmd}' on Windows.` };
    }

    if (action === 'close_window') {
      const q = cmd.toLowerCase();
      const out = await runPowerShell(`
        $q = '${psEscape(q)}';
        $procs = Get-Process | Where-Object { $_.MainWindowTitle -and ($_.ProcessName.ToLower().Contains($q) -or $_.MainWindowTitle.ToLower().Contains($q)) };
        $closed = @();
        foreach ($p in $procs) { $null = $p.CloseMainWindow(); $closed += $p.MainWindowTitle };
        if ($closed.Count -gt 0) { "Closed: " + ($closed -join ", ") } else { "No matching window found for $q" }
      `);
      return { ok: true, output: `🛑 ${out}` };
    }

    if (action === 'minimize_all') {
      await runPowerShell(`(New-Object -ComObject Shell.Application).MinimizeAll()`);
      return { ok: true, output: '🖥️ Minimized all windows / showed desktop.' };
    }

    if (action === 'list_windows') {
      const out = await runPowerShell(
        `Get-Process | Where-Object { $_.MainWindowTitle -ne '' } | Select-Object -ExpandProperty MainWindowTitle`
      );
      const lines = out.split(/\r?\n/).map((l) => l.trim()).filter(Boolean).slice(0, 25);
      return {
        ok: true,
        output: lines.length ? '🪟 Active Windows:\n' + lines.map((l) => `• ${l}`).join('\n') : 'No active windows found.',
      };
    }

    if (action === 'take_screenshot') {
      const shotPath = path.join(os.tmpdir(), `aria_shot_${Date.now()}.png`);
      await runPowerShell(`
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
        $bmp = New-Object System.Drawing.Bitmap $bounds.Width, $bounds.Height
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
        $bmp.Save('${psEscape(shotPath)}', [System.Drawing.Imaging.ImageFormat]::Png)
        $g.Dispose()
        $bmp.Dispose()
      `);
      const buf = await fs.readFile(shotPath);
      await fs.unlink(shotPath).catch(() => {});
      return {
        ok: true,
        output: '📸 Desktop screenshot captured.',
        screenshotBase64: buf.toString('base64'),
      };
    }

    if (action === 'volume_control') {
      const sub = cmd.toLowerCase();
      if (sub === 'mute' || sub === 'unmute') {
        await runPowerShell(`(New-Object -ComObject WScript.Shell).SendKeys([char]173)`);
        return { ok: true, output: sub === 'mute' ? '🔇 Toggled mute.' : '🔊 Toggled unmute.' };
      }
      if (sub === 'up') {
        await runPowerShell(`$w = New-Object -ComObject WScript.Shell; 1..5 | ForEach-Object { $w.SendKeys([char]175) }`);
        return { ok: true, output: '🔊 Volume increased.' };
      }
      if (sub === 'down') {
        await runPowerShell(`$w = New-Object -ComObject WScript.Shell; 1..5 | ForEach-Object { $w.SendKeys([char]174) }`);
        return { ok: true, output: '🔉 Volume decreased.' };
      }
      const levelMatch = String(task.summary || cmd).match(/\d+/);
      const level = levelMatch ? Math.max(0, Math.min(100, Number(levelMatch[0]))) : 50;
      const steps = Math.round(level / 2);
      await runPowerShell(
        `$w = New-Object -ComObject WScript.Shell; 1..50 | ForEach-Object { $w.SendKeys([char]174) }; 1..${steps} | ForEach-Object { $w.SendKeys([char]175) }`
      );
      return { ok: true, output: `🔊 Volume set to ~${level}%.` };
    }

    if (action === 'media_control') {
      const keyMap: Record<string, number> = {
        play: 179,
        pause: 179,
        toggle: 179,
        next: 176,
        prev: 177,
        previous: 177,
        stop: 178,
      };
      const code = keyMap[cmd.toLowerCase()] ?? 179;
      await runPowerShell(`(New-Object -ComObject WScript.Shell).SendKeys([char]${code})`);
      return { ok: true, output: `⏯ Media control sent: ${cmd || 'toggle'}` };
    }

    if (action === 'play_youtube') {
      const q = cmd.trim();
      const url = q ? await resolveFirstYouTubeVideoUrl(q) : 'https://www.youtube.com';
      await runPowerShell(`Start-Process '${psEscape(url)}'`);
      return { ok: true, output: q ? `▶️ Playing '${q}' on YouTube: ${url}` : '▶️ Opened YouTube.' };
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
      await runPowerShell(`
        $ws = New-Object -ComObject WScript.Shell;
        $yt = Get-Process | Where-Object { $_.MainWindowTitle -like '*YouTube*' } | Select-Object -First 1;
        if ($yt) { $null = $ws.AppActivate($yt.Id); Start-Sleep -Milliseconds 250 };
        $ws.SendKeys('${psEscape(keySeq)}');
      `);
      return { ok: true, output: `📺 YouTube control executed: ${sub || 'play/pause'}` };
    }

    if (action === 'play_spotify') {
      const q = cmd.trim();
      const uri = q ? `spotify:search:${encodeURIComponent(q)}` : 'spotify:';
      await runPowerShell(`
        Start-Process '${psEscape(uri)}';
        Start-Sleep -Milliseconds 1800;
        $ws = New-Object -ComObject WScript.Shell;
        $sp = Get-Process -Name Spotify -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle } | Select-Object -First 1;
        if ($sp) { $null = $ws.AppActivate($sp.Id) };
        if (-not '${psEscape(q)}') { $ws.SendKeys([char]179) };
      `);
      return { ok: true, output: q ? `🎵 Opened Spotify for '${q}'.` : '🎵 Opened Spotify and resumed playback.' };
    }

    if (action === 'whatsapp_message') {
      const contact = cmd.trim();
      const body = (task.file_content || '').trim();
      const digits = contact.replace(/\D/g, '');
      if (digits.length >= 8) {
        const uri = `whatsapp://send?phone=${digits}&text=${encodeURIComponent(body)}`;
        await runPowerShell(`
          Start-Process '${psEscape(uri)}';
          Start-Sleep -Milliseconds 2200;
          $ws = New-Object -ComObject WScript.Shell;
          $ws.SendKeys('{ENTER}');
        `);
        return { ok: true, output: `📱 Sent WhatsApp message to ${contact}.` };
      }
      await runPowerShell(`
        Start-Process 'whatsapp:';
        Start-Sleep -Milliseconds 2000;
        $ws = New-Object -ComObject WScript.Shell;
        Set-Clipboard -Value '${psEscape(contact)}';
        $ws.SendKeys('^f');
        Start-Sleep -Milliseconds 400;
        $ws.SendKeys('^v');
        Start-Sleep -Milliseconds 900;
        $ws.SendKeys('{DOWN}');
        Start-Sleep -Milliseconds 250;
        $ws.SendKeys('{ENTER}');
        Start-Sleep -Milliseconds 500;
        Set-Clipboard -Value '${psEscape(body)}';
        $ws.SendKeys('^v');
        Start-Sleep -Milliseconds 300;
        $ws.SendKeys('{ENTER}');
      `);
      return { ok: true, output: `📱 Sent WhatsApp message to '${contact}': "${body}"` };
    }

    if (action === 'list_files') {
      const dir = resolveUserPath(task.target_path || cmd);
      const entries = await fs.readdir(dir);
      return {
        ok: true,
        output: `📁 Items in ${dir}:\n` + entries.slice(0, 40).map((e) => `• ${e}`).join('\n'),
      };
    }

    if (action === 'create_file_folder') {
      let baseDir = resolveUserPath(task.target_path);
      if (task.folder_name) {
        baseDir = path.join(baseDir, task.folder_name.trim());
      }
      await fs.mkdir(baseDir, { recursive: true });
      if (task.file_name) {
        const filePath = path.join(baseDir, task.file_name.trim());
        await fs.writeFile(filePath, task.file_content || '', 'utf8');
        return { ok: true, output: `📄 Created file: ${filePath}` };
      }
      return { ok: true, output: `📁 Created folder: ${baseDir}` };
    }

    if (action === 'delete_file' || action === 'delete_folder') {
      const target = resolveUserPath(task.target_path || task.folder_name || task.file_name || cmd);
      await fs.rm(target, { recursive: true, force: true });
      return { ok: true, output: `🗑️ Deleted: ${target}` };
    }

    if (action === 'create_zip') {
      const src = resolveUserPath(task.target_path || cmd);
      const destName = (task.file_name || `${path.basename(src)}.zip`).replace(/\.zip$/i, '') + '.zip';
      const dest = path.join(os.homedir(), 'Desktop', destName);
      await runPowerShell(`Compress-Archive -Path '${psEscape(src)}' -DestinationPath '${psEscape(dest)}' -Force`);
      return { ok: true, output: `📦 Archive created: ${dest}` };
    }

    if (action === 'gui_type') {
      await runPowerShell(`(New-Object -ComObject WScript.Shell).SendKeys('${psEscape(cmd)}')`);
      return { ok: true, output: `⌨️ Typed: "${cmd.slice(0, 60)}"` };
    }

    if (action === 'web_search') {
      const url = /^https?:\/\//i.test(cmd)
        ? cmd
        : `https://www.google.com/search?q=${encodeURIComponent(cmd)}`;
      await runPowerShell(`Start-Process '${psEscape(url)}'`);
      return { ok: true, output: `🌐 Opened browser for '${cmd}'.` };
    }

    return { ok: false, output: `Unsupported desktop action: ${action}` };
  } catch (err) {
    return {
      ok: false,
      output: `❌ Windows execution error: ${err instanceof Error ? err.message : String(err)}`,
    };
  }
}
