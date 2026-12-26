// Port of aria-core/tool_executor.py & aria-core/project_registry.json

import * as memory from './memoryStore.ts';
import * as janitor from './janitor.ts';
import * as pcBridge from './pcBridge.ts';
import * as workspace from './workspaceService.ts';
import { executeDesktopActionLocally } from './desktopExecutor.ts';
import type { AriaTask } from './intentParser.ts';

export interface ProjectEntry {
  id: string;
  aliases: string[];
  path: string;
  start_cmd: string;
  dev_url: string | null;
  type: string;
  description: string;
}

export const PROJECT_REGISTRY: ProjectEntry[] = [
  {
    id: 'certify',
    aliases: ['certify', 'certificate', 'cert gen', 'certificate generator'],
    path: 'D:\\Certify',
    start_cmd: 'start.bat',
    dev_url: 'http://localhost:3000',
    type: 'nextjs',
    description: 'Automated certificate generator and emailer (Next.js)',
  },
  {
    id: 'screensnipe',
    aliases: ['screensnipe', 'screen snipe', 'snipe', 'circle to search'],
    path: 'D:\\Anything From S\\Screen snipe',
    start_cmd: '.\\venv\\Scripts\\python.exe src\\main.py',
    dev_url: null,
    type: 'python-desktop',
    description: 'Circle-to-search desktop AI tool (PyQt6 + Gemini/Ollama)',
  },
  {
    id: 'nikeluxuryweb',
    aliases: ['nike', 'nikelux', 'nike luxury', 'nike web'],
    path: 'D:\\d_vol\\AI-AIS\\Projects\\NikeLuxuryWeb',
    start_cmd: 'npm run dev',
    dev_url: 'http://localhost:5173',
    type: 'vite',
    description: 'Nike luxury web project (Vite)',
  },
  {
    id: 'pomodoro',
    aliases: ['pomodoro', 'timer', 'pomodoro timer'],
    path: 'D:\\d_vol\\AI-AIS\\Projects\\pomodoro',
    start_cmd: 'npm run dev',
    dev_url: 'http://localhost:5174',
    type: 'vite',
    description: 'Pomodoro timer web app (Vite)',
  },
  {
    id: 'webproject',
    aliases: ['webproject', 'web project'],
    path: 'D:\\d_vol\\AI-AIS\\Projects\\WebProject',
    start_cmd: 'npm run dev',
    dev_url: 'http://localhost:5175',
    type: 'vite',
    description: 'General web project (Vite)',
  },
  {
    id: 'aria',
    aliases: ['aria', 'aria core', 'aria daemon', 'telegram bot'],
    path: 'D:\\d_vol\\AI-AIS\\aria-core',
    start_cmd: 'tsx server.ts',
    dev_url: 'http://localhost:3000',
    type: 'node-web',
    description: 'ARIA Web Console & Telegram Daemon (Migrated to Node.js)',
  },
];

const DESKTOP_ONLY_ACTIONS = new Set([
  'open_app',
  'close_window',
  'minimize_all',
  'take_screenshot',
  'volume_control',
  'gui_click',
  'gui_type',
  'whatsapp_message',
  'media_control',
  'convert_to_pdf',
  'create_zip',
  'play_spotify',
  'play_youtube',
  'youtube_control',
  'list_windows',
  'list_files',
  'create_file_folder',
  'delete_folder',
  'delete_file',
  'dev_task',
]);

export interface ToolExecutionResult {
  output: string;
  migrated: boolean;
  status: number;
  uiAction?: 'start_voice' | 'stop_voice';
  screenshotBase64?: string;
}

export async function executeTool(
  task: AriaTask,
  userId = 'web-user',
  workspaceToken?: string | null
): Promise<ToolExecutionResult> {
  const action = task.action;

  if (action === 'start_voice_assistant') {
    return {
      output: '🎙️ Dynamic Island Voice listening activated. Speak your command or say "switch to local" / "switch to cloud".',
      migrated: true,
      status: 200,
      uiAction: 'start_voice',
    };
  }

  if (action === 'stop_voice_assistant') {
    return {
      output: '🛑 Dynamic Island Voice listening stopped.',
      migrated: true,
      status: 200,
      uiAction: 'stop_voice',
    };
  }

  if (action === 'add_todo') {
    const res = memory.addTodo(task.command || task.file_content || task.summary || '');
    return { output: res.message, migrated: true, status: 200 };
  }

  if (action === 'list_todos') {
    const all = memory.getTodos('all');
    if (all.length === 0) {
      return { output: '📋 Your Obsidian Todo list is currently empty.', migrated: true, status: 200 };
    }
    const pending = all.filter((t) => !t.completed);
    const done = all.filter((t) => t.completed);
    const lines = ['📋 Obsidian Todo List:'];
    if (pending.length) {
      lines.push(`\n⏳ Pending (${pending.length}):`);
      pending.forEach((t) => lines.push(`• [ ] ${t.task}`));
    }
    if (done.length) {
      lines.push(`\n✅ Completed (${done.length}):`);
      done.slice(0, 5).forEach((t) => lines.push(`• [x] ${t.task}`));
    }
    return { output: lines.join('\n'), migrated: true, status: 200 };
  }

  if (action === 'complete_todo') {
    const res = memory.completeTodo(task.command || task.summary || '');
    return { output: res.message, migrated: true, status: 200 };
  }

  if (action === 'remove_todo') {
    const res = memory.removeTodo(task.command || task.summary || '');
    return { output: res.message, migrated: true, status: 200 };
  }

  if (action === 'add_reminder') {
    const res = memory.addReminder(task.command || task.file_content || '', task.folder_name);
    return { output: res.message, migrated: true, status: 200 };
  }

  if (action === 'list_reminders') {
    const list = memory.getReminders(false);
    if (!list.length) {
      return { output: '⏰ No reminders configured in Obsidian.', migrated: true, status: 200 };
    }
    const active = list.filter((r) => r.active);
    const lines = ['⏰ Obsidian Reminders:'];
    if (active.length) {
      lines.push(`\n🔔 Active (${active.length}):`);
      active.forEach((r) => lines.push(`• [${r.dueTime}] ${r.text}`));
    } else {
      lines.push('\n🔕 No active reminders right now.');
    }
    return { output: lines.join('\n'), migrated: true, status: 200 };
  }

  if (action === 'dismiss_reminder') {
    const res = memory.dismissReminder(task.command || '');
    return { output: res.message, migrated: true, status: 200 };
  }

  if (action === 'save_note') {
    const title = task.file_name || task.folder_name || 'Quick Note';
    const content = task.file_content || task.command || task.summary || '';
    const res = memory.saveNote(title, content);
    return { output: res.message, migrated: true, status: 200 };
  }

  if (action === 'read_obsidian_note') {
    const note = memory.readNote(task.command || task.file_name || '');
    if (!note) {
      return { output: `📂 Note '${task.command || task.file_name}' not found.`, migrated: true, status: 200 };
    }
    return { output: `📄 Note: ${note.title}.md\n\n${note.content}`, migrated: true, status: 200 };
  }

  if (action === 'search_obsidian') {
    const q = (task.command || '').trim();
    const matches = memory.searchVault(q, 5);
    if (!matches.length) {
      return { output: `🔍 No notes found matching '${q}'.`, migrated: true, status: 200 };
    }
    return {
      output:
        `🔍 Found ${matches.length} Obsidian note(s):\n` +
        matches.map((m) => `• ${m.note}: ${m.snippet}`).join('\n'),
      migrated: true,
      status: 200,
    };
  }

  if (action === 'sync_obsidian') {
    const facts = Object.keys(memory.getAllFacts()).length;
    const todosCount = memory.getTodos('all').length;
    const remCount = memory.getReminders(false).length;
    const notesCount = memory.listNotes().length;
    return {
      output: `🌌 Aria Obsidian Memory Vault Active!\n• Facts: ${facts}\n• Todos: ${todosCount}\n• Reminders: ${remCount}\n• Notes: ${notesCount}`,
      migrated: true,
      status: 200,
    };
  }

  if (action === 'show_profile') {
    const facts = memory.getAllFacts();
    return {
      output:
        `👤 Personal Assistant Profile\n` +
        `• Name: ${facts.user_name || 'User'}\n` +
        `• Active Engine: ${facts.active_model_mode || 'CLOUD'} (${facts.active_llm_model || 'gemini-4-hydrogen'})\n` +
        `• Storage: In-memory Obsidian Markdown Store`,
      migrated: true,
      status: 200,
    };
  }

  if (action === 'set_memory_trigger') {
    const phrase = (task.command || '').trim();
    if (!phrase) return { output: '⚠️ No trigger phrase provided.', migrated: true, status: 200 };
    memory.setTrigger(phrase, task.summary || 'Triggered!');
    return {
      output: `🔔 Trigger set! I'll remind you when you say: '${phrase}'`,
      migrated: true,
      status: 200,
    };
  }

  if (action === 'list_projects') {
    return {
      output:
        '📁 Registered Projects:\n' +
        PROJECT_REGISTRY.map((p) => `• ${p.id} (${p.type}) — ${p.description}`).join('\n'),
      migrated: true,
      status: 200,
    };
  }

  if (action === 'janitor_clean') {
    const plan = await janitor.generateJanitorPlan(task.command || task.summary || 'Safe cache cleanup');
    const live = pcBridge.isBridgeConnected();
    const session = await janitor.executeJanitorPlanLive(plan, false);
    const lines = session.results.map((r) => `${r.status_icon} ${r.action_summary} (+${r.space_reclaimed_gb.toFixed(2)} GB)`);
    return {
      output: `🧹 Janitor Cleanup Finished! Reclaimed ${session.totalReclaimedGb} GB ${live ? '(live on your Windows PC)' : '(simulated — connect PC Bridge for live cleanup)'}\n\n${lines.join('\n')}`,
      migrated: true,
      status: 200,
    };
  }

  if (action === 'token_quota') {
    const metrics = memory.getEngineMetric('API1');
    const tokens = metrics?.tokensConsumed ?? 0;
    return {
      output: `📊 Token Quota Status\n• Session Tokens Consumed: ${tokens.toLocaleString()}\n• Status Code: ${metrics?.statusCode ?? 200}`,
      migrated: true,
      status: 200,
    };
  }

  if (action === 'send_gmail') {
    const token = workspace.getActiveWorkspaceToken(workspaceToken);
    if (!token) {
      return {
        output: '🔐 Sign in with Google in the "Google Workspace" tab first so Aria can send Gmail messages with your permission.',
        migrated: true,
        status: 401,
      };
    }
    const res = await workspace.sendGmailMessage(token, {
      to: (task.command || '').trim(),
      subject: (task.file_name || 'Message from Aria').trim(),
      body: (task.file_content || task.summary || '').trim(),
    });
    return { output: res.message, migrated: true, status: res.status };
  }

  if (action === 'add_calendar_event') {
    const token = workspace.getActiveWorkspaceToken(workspaceToken);
    if (!token) {
      return {
        output: '🔐 Sign in with Google in the "Google Workspace" tab first so Aria can add Google Calendar reminders with your permission.',
        migrated: true,
        status: 401,
      };
    }
    const win = workspace.parseNaturalEventWindow(task.folder_name);
    const res = await workspace.createCalendarEvent(token, {
      summary: (task.command || task.summary || 'Reminder').trim(),
      description: task.file_content || 'Scheduled via Aria AI Assistant',
      startIso: win.startIso,
      endIso: win.endIso,
    });
    return { output: res.message, migrated: true, status: res.status };
  }

  if (action === 'list_calendar_events') {
    const token = workspace.getActiveWorkspaceToken(workspaceToken);
    if (!token) {
      return {
        output: '🔐 Sign in with Google in the "Google Workspace" tab first so Aria can view your Google Calendar events.',
        migrated: true,
        status: 401,
      };
    }
    const res = await workspace.listUpcomingCalendarEvents(token, 10);
    return { output: res.message, migrated: true, status: res.status };
  }

  if (action === 'web_search') {
    const q = (task.command || '').trim();
    const url = /^https?:\/\//i.test(q) ? q : `https://www.google.com/search?q=${encodeURIComponent(q)}`;
    if (process.platform === 'win32') {
      const localRes = await executeDesktopActionLocally(task);
      return { output: `${localRes.output}\n${url}`, migrated: true, status: 200 };
    }
    if (pcBridge.isBridgeConnected()) {
      const br = await pcBridge.dispatchToBridge('desktop_action', { task }, 20_000);
      if (br.ok) {
        return { output: `${br.output || `🌐 Opened browser for '${q}'.`}\n${url}`, migrated: true, status: 200 };
      }
    }
    return {
      output: `🌐 Web Search prepared for '${q}': ${url}`,
      migrated: true,
      status: 200,
    };
  }

  if (action === 'cert_workflow') {
    return {
      output: '📜 Certificate Workflow ready. Upload a PDF template and CSV recipient list via the API.',
      migrated: true,
      status: 200,
    };
  }

  if (DESKTOP_ONLY_ACTIONS.has(action)) {
    // 1. Running directly on Windows host
    if (process.platform === 'win32') {
      const res = await executeDesktopActionLocally(task);
      memory.logAudit(userId, action, task.risk_level || 'LOW', task.summary, res.ok ? 'EXECUTED_LOCAL_WIN' : 'ERROR', res.output);
      return {
        output: res.output,
        migrated: true,
        status: res.ok ? 200 : 500,
        screenshotBase64: res.screenshotBase64,
      };
    }

    // 2. Running in cloud preview with Windows PC Bridge connected
    if (pcBridge.isBridgeConnected()) {
      const br = await pcBridge.dispatchToBridge('desktop_action', { task }, 30_000);
      const output = br.output || br.error || `Completed ${action}.`;
      memory.logAudit(userId, action, task.risk_level || 'LOW', task.summary, br.ok ? 'EXECUTED_PC_BRIDGE' : 'BRIDGE_ERROR', output);
      return {
        output,
        migrated: true,
        status: br.ok ? 200 : 500,
        screenshotBase64: br.screenshotBase64,
      };
    }

    // 3. PC Bridge not running yet — guide user clearly
    memory.logAudit(userId, action, task.risk_level || 'LOW', task.summary, 'PC_BRIDGE_OFFLINE');
    return {
      output:
        `🖥️ Windows PC Bridge is offline right now, so Aria can't reach your desktop to run '${action}'.\n\n` +
        `To give Aria full desktop + local 7B access:\n` +
        `1. Open Aria Web Console → "Telegram & System" tab\n` +
        `2. Click "Download pc-bridge.mjs"\n` +
        `3. Run: node pc-bridge.mjs on your Windows PC`,
      migrated: false,
      status: 503,
    };
  }

  return {
    output: `Action '${action}' recognized but has no execution handler.`,
    migrated: false,
    status: 501,
  };
}
