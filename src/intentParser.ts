// Port of aria-core/intent_parser.py — bug-free fast-path + multi-provider LLM intent parsing

import { generate, getConfiguredProviders } from './llmRouter.ts';
import * as memory from './memoryStore.ts';

export interface AriaTask {
  action: string;
  target_path?: string | null;
  folder_name?: string | null;
  file_name?: string | null;
  file_content?: string | null;
  command?: string | null;
  summary: string;
  risk_level: 'LOW' | 'HIGH';
}

export interface ParsedIntent {
  is_chat?: boolean;
  chat_reply?: string | null;
  is_model_switch?: boolean;
  target_mode?: string;
  is_complex?: boolean;
  tasks: AriaTask[];
}

const ALLOWED_ACTIONS = [
  'create_file_folder',
  'delete_folder',
  'delete_file',
  'close_window',
  'open_app',
  'minimize_all',
  'play_youtube',
  'youtube_control',
  'play_spotify',
  'web_search',
  'take_screenshot',
  'list_files',
  'list_windows',
  'set_memory_trigger',
  'volume_control',
  'create_zip',
  'convert_to_pdf',
  'gui_click',
  'gui_type',
  'whatsapp_message',
  'send_gmail',
  'add_calendar_event',
  'list_calendar_events',
  'media_control',
  'dev_task',
  'cert_workflow',
  'list_projects',
  'janitor_clean',
  'start_voice_assistant',
  'stop_voice_assistant',
  'sync_obsidian',
  'search_obsidian',
  'read_obsidian_note',
  'add_todo',
  'list_todos',
  'complete_todo',
  'remove_todo',
  'add_reminder',
  'list_reminders',
  'dismiss_reminder',
  'save_note',
  'show_profile',
];

function getSystemPrompt(userId: string): string {
  const nowStr = new Date().toLocaleString('en-US', {
    weekday: 'long',
    year: 'numeric',
    month: 'long',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
  const facts = memory.getAllFacts();
  const history = memory.getRecentHistory(userId, 6);
  const factsStr =
    Object.entries(facts)
      .map(([k, v]) => `- ${k}: ${v}`)
      .join('\n') || 'None.';

  return `You are Aria. Current Time: ${nowStr}.

Known Facts:
${factsStr}

Recent Conversation:
${history}

Personality:
- You are Aria. Talk like a real person, not a chatbot.
- SHORT replies only — 1 to 2 sentences unless the user needs more.
- Be blunt, casual, direct. Like texting a smart friend.

RULES:
1. NEVER stall ("Please wait", "One moment"). Act immediately.
2. NEVER return null for chat_reply when is_chat is true.
3. action must be one of: ${ALLOWED_ACTIONS.join(' | ')}.
4. risk_level is "HIGH" for delete_folder, delete_file, whatsapp_message, send_gmail, and add_calendar_event. Everything else is "LOW".
   - For send_gmail: command = recipient email, file_name = subject, file_content = email body.
   - For add_calendar_event: command = event title, folder_name = date/time phrase (e.g. "tomorrow at 5pm").
   - For whatsapp_message: command = contact name or phone number, file_content = message text.
5. Return ONLY valid JSON:
Conversational reply: {"is_chat": true, "chat_reply": "reply", "tasks": []}
Action reply: {"is_chat": false, "chat_reply": null, "tasks": [{"action": "...", "target_path": null, "folder_name": null, "file_name": null, "file_content": null, "command": "...", "summary": "...", "risk_level": "LOW"}]}`;
}

export function cleanJsonResponse(rawText: string): ParsedIntent {
  let text = (rawText || '').trim();
  if (text.includes('```json')) {
    text = text.split('```json')[1].split('```')[0].trim();
  } else if (text.includes('```')) {
    text = text.split('```')[1].split('```')[0].trim();
  }
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  if (start !== -1 && end !== -1) {
    text = text.slice(start, end + 1);
  }
  text = text
    .replace(/[\u201c\u201d]/g, '"')
    .replace(/[\u2018\u2019]/g, "'")
    .replace(/,\s*([}\]])/g, '$1');

  try {
    const parsed = JSON.parse(text) as ParsedIntent;
    if (!Array.isArray(parsed.tasks)) parsed.tasks = [];
    return parsed;
  } catch {
    if (text) {
      return { is_chat: true, chat_reply: text, tasks: [] };
    }
    return {
      is_chat: true,
      chat_reply: '⚠️ I had trouble forming a response. Try again.',
      tasks: [],
    };
  }
}

export async function parseUserCommand(
  userText: string,
  userId = 'web-user',
  autonomyMode = false
): Promise<ParsedIntent> {
  const clean = userText.trim();
  const lower = clean.toLowerCase();

  // 1. Engine / Mode Switching (including voice phrases from aria-voice/main.py & aria-core)
  const localPhrases = [
    'change to local',
    'use local model',
    'switch to local',
    'use local',
    'local mode',
    'local llm',
    'use ollama',
    'switch to ollama',
    'enable local',
    'go offline',
  ];
  const cloudPhrases = [
    'change to cloud',
    'use cloud model',
    'switch to cloud',
    'use cloud',
    'cloud mode',
    'cloud llm',
    'use gemini',
    'switch to gemini',
    'enable cloud',
    'go online',
  ];

  if (localPhrases.some((p) => lower.includes(p))) {
    return { is_model_switch: true, target_mode: 'LOCAL', tasks: [] };
  }
  if (cloudPhrases.some((p) => lower.includes(p))) {
    return { is_model_switch: true, target_mode: 'CLOUD', tasks: [] };
  }
  if (['change to api1', 'switch to api1', 'use api1'].some((p) => lower.includes(p))) {
    return { is_model_switch: true, target_mode: 'API1', tasks: [] };
  }
  if (['change to api2', 'switch to api2', 'use api2'].some((p) => lower.includes(p))) {
    return { is_model_switch: true, target_mode: 'API2', tasks: [] };
  }
  if (
    [
      'change to openrouter',
      'switch to openrouter',
      'use openrouter',
      'change to open router',
      'switch to open router',
      'use open router',
    ].some((p) => lower.includes(p))
  ) {
    return { is_model_switch: true, target_mode: 'OPENROUTER', tasks: [] };
  }
  if (['change to groq', 'switch to groq', 'use groq'].some((p) => lower.includes(p))) {
    return { is_model_switch: true, target_mode: 'GROQ', tasks: [] };
  }

  // 2. Voice Assistant start/stop
  const voiceStart = [
    'activate voice',
    'talk to me',
    'start voice',
    'launch voice',
    'open voice',
    'enable voice',
    'voice mode',
  ];
  if (voiceStart.some((p) => lower.includes(p))) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'start_voice_assistant', summary: 'Activate Dynamic Island Voice', risk_level: 'LOW' }],
    };
  }
  const voiceStop = ['stop voice', 'close voice', 'kill voice', 'disable voice', 'exit voice'];
  if (voiceStop.some((p) => lower.includes(p))) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'stop_voice_assistant', summary: 'Stop Dynamic Island Voice', risk_level: 'LOW' }],
    };
  }

  // 3. Model / Engine diagnostics
  if (
    [
      'which model',
      'what model',
      'current model',
      'active model',
      'what llm',
      'which llm',
      'are you on local',
      'are you local or cloud',
    ].some((k) => lower.includes(k))
  ) {
    const active = (memory.getFact('active_model_mode') || 'CLOUD').toUpperCase();
    const model = memory.getFact('active_llm_model') || 'gemini-4-hydrogen';
    const desc = active === 'LOCAL' ? 'Local Ollama (qwen2.5:7b)' : `${active} (${model})`;
    return {
      is_chat: true,
      chat_reply: `Active engine is ${active} — running ${desc}.`,
      tasks: [],
    };
  }

  // 4. Profile
  const profilePhrases = [
    'who am i',
    'whoami',
    'my profile',
    'show profile',
    'get profile',
    'what do you know about me',
    'my preferences',
  ];
  if (profilePhrases.includes(lower.replace(/\?+$/, '').trim())) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'show_profile', summary: 'Show Obsidian user profile & facts', risk_level: 'LOW' }],
    };
  }

  // 5. Todos
  if (
    /^(?:show|list|get|view|what(?:'?s|\s+is)\s+on)?\s*(?:all\s+)?(?:my\s+)?(?:todos?|to-dos?|tasks?)(?:\s+list)?\??$/i.test(
      lower
    )
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'list_todos', summary: 'List Obsidian todo tasks', risk_level: 'LOW' }],
    };
  }

  const mDone = lower.match(
    /^(?:mark\s+(?:task\s+|todo\s+)?(.+?)\s+as\s+(?:done|completed)|complete\s+(?:task\s+|todo\s+)?(.+)|finish\s+(?:task\s+|todo\s+)?(.+)|done\s+(.+))$/i
  );
  if (mDone) {
    const taskText = (mDone[1] || mDone[2] || mDone[3] || mDone[4] || '').trim();
    if (taskText && !['file', 'window', 'folder'].some((k) => taskText.includes(k))) {
      return {
        is_chat: false,
        chat_reply: null,
        tasks: [
          {
            action: 'complete_todo',
            command: taskText,
            summary: `Complete todo: ${taskText}`,
            risk_level: 'LOW',
          },
        ],
      };
    }
  }

  const mRemTodo = lower.match(
    /^(?:remove|delete)\s+(?:task\s+|todo\s+)?(.+?)(?:\s+from\s+(?:my\s+)?(?:todos?|to-dos?|tasks?)(?:\s+list)?)?$/i
  );
  if (
    mRemTodo &&
    !['folder', 'file', 'dir', 'directory', 'reminder', 'window'].some((k) => lower.includes(k))
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'remove_todo',
          command: mRemTodo[1].trim(),
          summary: `Remove todo: ${mRemTodo[1].trim()}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mAddTodo =
    clean.match(/^(?:add|put)\s+(.+?)\s+(?:to|in|on)\s+(?:my\s+)?(?:todos?|to-dos?|tasks?)(?:\s+list)?$/i) ||
    clean.match(/^(?:add\s+to\s+(?:my\s+)?(?:todos?|to-dos?|tasks?)(?:\s+list)?)\s*[:\-]?\s*(.+)$/i) ||
    clean.match(/^(?:add\s+todo|add\s+to\s+do|add\s+task|todo:?|task:?)\s*[:\-]?\s*(.+)$/i);
  if (mAddTodo && !lower.includes('reminder') && !lower.includes('note')) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'add_todo',
          command: mAddTodo[1].trim(),
          summary: `Add todo: ${mAddTodo[1].trim()}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  // 6. Reminders & Triggers
  if (/^(?:show|list|get|view|what\s+are)?\s*(?:all\s+)?(?:my\s+)?reminders\??$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'list_reminders', summary: 'List Obsidian reminders', risk_level: 'LOW' }],
    };
  }

  const mDismissRem = clean.match(/^(?:dismiss|clear|remove|delete|cancel)\s+reminder\s+(.+)$/i);
  if (mDismissRem) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'dismiss_reminder',
          command: mDismissRem[1].trim(),
          summary: `Dismiss reminder: ${mDismissRem[1].trim()}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mTrigger = clean.match(/^remind\s+me\s+(?:to\s+)?(.+?)\s+when\s+(?:i\s+say\s+)?['"]?(.+?)['"]?$/i);
  if (mTrigger) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'set_memory_trigger',
          command: mTrigger[2].trim(),
          summary: `Remind: ${mTrigger[1].trim()}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mAddRem = clean.match(
    /^(?:remind\s+me\s+to|remind\s+me|set\s+a?\s*reminder\s+(?:to|for)|add\s+reminder)\s+(.+)$/i
  );
  if (mAddRem) {
    const remFull = mAddRem[1].trim();
    const timeSplit = remFull.match(/\s+(at|on|by|in|tomorrow|tonight)\s+(.+)$/i);
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'add_reminder',
          folder_name: timeSplit ? timeSplit[0].trim() : null,
          command: timeSplit ? remFull.slice(0, timeSplit.index).trim() || remFull : remFull,
          summary: `Add reminder: ${remFull}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  // 7. Quick Notes & Obsidian
  const mNote = clean.match(
    /^(?:take\s+(?:a\s+)?note|save\s+note|new\s+note|note\s+down|write\s+down)\s*[:\-]?\s*(.+)$/i
  );
  if (mNote && !['file', 'code', 'script'].some((k) => lower.includes(k))) {
    const noteText = mNote[1].trim();
    let title = 'Quick Note';
    let content = noteText;
    if (noteText.includes(':') && noteText.split(':')[0].length < 30) {
      const idx = noteText.indexOf(':');
      title = noteText.slice(0, idx).trim();
      content = noteText.slice(idx + 1).trim();
    }
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'save_note',
          file_name: title,
          file_content: content,
          summary: `Save note '${title}'`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  if (
    ['sync obsidian', 'obsidian status', 'vault status', 'sync to obsidian'].some((p) => lower.includes(p))
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'sync_obsidian', summary: 'View Obsidian Vault memory status', risk_level: 'LOW' }],
    };
  }

  const mObsSearch = clean.match(/(?:search|find)\s+(?:in\s+)?(?:obsidian|my notes|vault)\s+(?:for\s+)?(.+)/i);
  if (mObsSearch) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'search_obsidian',
          command: mObsSearch[1].trim(),
          summary: `Search Obsidian for '${mObsSearch[1].trim()}'`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mObsRead = clean.match(/read\s+(?:obsidian\s+note|note)\s+(.+)/i);
  if (mObsRead) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'read_obsidian_note',
          command: mObsRead[1].trim(),
          summary: `Read note '${mObsRead[1].trim()}'`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  // 8. Projects & Janitor
  if (['list projects', 'show projects', 'my projects'].some((k) => lower.includes(k))) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'list_projects', summary: 'List registered projects', risk_level: 'LOW' }],
    };
  }

  if (
    [
      'clean disk',
      'clean my disk',
      'clean cache',
      'clear cache',
      'clean temp',
      'clear temp',
      'run janitor',
      'janitor clean',
      'system cleanup',
    ].some((k) => lower.includes(k))
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'janitor_clean',
          command: clean,
          summary: 'ARIA Janitor System Cleanup',
          risk_level: 'LOW',
        },
      ],
    };
  }

  // 9. Gmail, Google Calendar, & WhatsApp Fast-Paths
  const mGmail =
    clean.match(
      /^(?:send\s+(?:a\s+)?(?:gmail|email|mail)\s+to|email|gmail)\s+([^\s,;]+@[^\s,;]+)(?:\s+(?:with\s+)?subject\s+['"]?([^'"]+?)['"]?)?(?:\s+(?:body|saying|message|text|:|-)\s*(.+))?$/i
    ) ||
    clean.match(/^send\s+(?:a\s+)?(?:gmail|email|mail)\s+to\s+([^\s,;]+@[^\s,;]+)\s*[:,-]\s*(.+)$/i);
  if (mGmail) {
    const to = mGmail[1].trim();
    const hasExplicitSubject = mGmail.length >= 4 && mGmail[2] && mGmail[3];
    const subject = hasExplicitSubject ? mGmail[2].trim() : 'Message from Aria';
    const body = (hasExplicitSubject ? mGmail[3] : mGmail[3] || mGmail[2] || '').trim();
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'send_gmail',
          command: to,
          file_name: subject,
          file_content: body || '(No message body)',
          summary: `Send Gmail to ${to} — Subject: "${subject}"${body ? ` — Body: "${body.slice(0, 120)}"` : ''}`,
          risk_level: 'HIGH',
        },
      ],
    };
  }

  if (
    /^(?:show|list|view|check|what(?:'s|\s+is)\s+on)\s+(?:my\s+)?(?:google\s+)?calendar(?:\s+events)?\??$|^my\s+(?:calendar|schedule)\??$/i.test(
      lower
    )
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'list_calendar_events', summary: 'List upcoming Google Calendar events', risk_level: 'LOW' }],
    };
  }

  const mCal =
    clean.match(
      /^(?:add|create|set|schedule)\s+(?:a\s+)?(?:google\s+)?calendar\s+(?:reminder|event)\s+(?:for\s+|to\s+)?(.+)$/i
    ) ||
    clean.match(
      /^(?:add|put|schedule)\s+(.+?)\s+(?:to|in|on)\s+(?:my\s+)?(?:google\s+)?calendar(?:\s+(.+))?$/i
    ) ||
    clean.match(/^remind\s+me\s+(?:on|in)\s+(?:my\s+)?(?:google\s+)?calendar\s+(?:to\s+)?(.+)$/i);
  if (mCal) {
    const rawEvent = (mCal[1] + (mCal[2] ? ` ${mCal[2]}` : '')).trim();
    const timeSplit = rawEvent.match(/\s+(at|on|tomorrow|today|tonight|in\s+\d+\s*(?:min|minute|minutes|hr|hour|hours))\b(.*)$/i);
    const title = timeSplit ? rawEvent.slice(0, timeSplit.index).trim() || rawEvent : rawEvent;
    const timeHint = timeSplit ? timeSplit[0].trim() : null;
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'add_calendar_event',
          command: title,
          folder_name: timeHint,
          summary: `Add Google Calendar reminder: "${title}"${timeHint ? ` (${timeHint})` : ''}`,
          risk_level: 'HIGH',
        },
      ],
    };
  }

  const mWa =
    clean.match(
      /^(?:send\s+(?:a\s+)?whatsapp(?:\s+message)?\s+to|whatsapp|message\s+on\s+whatsapp)\s+([^:,-]+?)(?:\s+(?:saying|that|message)\s+|\s*[:,-]\s*)(.+)$/i
    ) ||
    clean.match(/^(?:message|text)\s+(.+?)\s+on\s+whatsapp\s*(?:saying|:|-)?\s*(.+)$/i);
  if (mWa) {
    const contact = mWa[1].trim();
    const body = mWa[2].trim();
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'whatsapp_message',
          command: contact,
          file_content: body,
          summary: `Send WhatsApp to ${contact}: "${body.slice(0, 120)}"`,
          risk_level: 'HIGH',
        },
      ],
    };
  }

  // 9b. Web search & direct URLs
  const mSearch = clean.match(/^(?:search(?:\s+for)?|google|look up)\s+(.+)/i);
  if (mSearch) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'web_search',
          command: mSearch[1].trim(),
          summary: `Search: ${mSearch[1].trim()}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mUrl = clean.match(/^(?:open|go\s+to|visit)\s+(https?:\/\/\S+|[a-zA-Z0-9-]+\.(?:com|org|net|io|ai|dev|edu|gov|in|co)(?:\/\S*)?)$/i);
  if (mUrl) {
    const rawUrl = mUrl[1].trim();
    const url = /^https?:\/\//i.test(rawUrl) ? rawUrl : `https://${rawUrl}`;
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'web_search', command: url, summary: `Open ${url}`, risk_level: 'LOW' }],
    };
  }

  // 10. Desktop Fast-Path Commands (work directly on Windows or via PC Bridge)
  if (
    /^(?:next\s+video|change\s+(?:the\s+)?video|skip\s+(?:this\s+)?video)$/i.test(lower)
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'youtube_control', command: 'next', summary: 'Switch to next YouTube video', risk_level: 'LOW' }],
    };
  }
  if (/^(?:prev(?:ious)?\s+video|go\s+back\s+video|last\s+video)$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'youtube_control', command: 'previous', summary: 'Switch to previous YouTube video', risk_level: 'LOW' }],
    };
  }
  if (/^(?:fullscreen\s+video|youtube\s+fullscreen|full\s+screen\s+youtube)$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'youtube_control', command: 'fullscreen', summary: 'Toggle YouTube fullscreen', risk_level: 'LOW' }],
    };
  }
  if (/^(?:pause|play|resume)\s+(?:the\s+)?video$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'youtube_control', command: 'toggle', summary: 'Toggle YouTube video playback', risk_level: 'LOW' }],
    };
  }
  if (/^(?:fast\s+forward|skip\s+forward|forward\s+video)$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'youtube_control', command: 'forward', summary: 'Fast forward YouTube video', risk_level: 'LOW' }],
    };
  }
  if (/^(?:rewind(?:\s+video)?|go\s+back\s+10\s*s)$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'youtube_control', command: 'rewind', summary: 'Rewind YouTube video', risk_level: 'LOW' }],
    };
  }

  if (
    /^(?:take\s+(?:a\s+)?)?screenshot(?:\s+(?:of\s+)?(?:my\s+)?(?:screen|desktop|pc))?$|^capture\s+(?:my\s+)?(?:screen|desktop)$/i.test(
      lower
    )
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'take_screenshot', summary: 'Capture desktop screenshot', risk_level: 'LOW' }],
    };
  }

  if (/^(?:minimize\s+all(?:\s+windows)?|show\s+(?:my\s+)?desktop|hide\s+all\s+windows)$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'minimize_all', summary: 'Minimize all windows', risk_level: 'LOW' }],
    };
  }

  if (
    /^(?:list|show|get)\s+(?:open\s+|active\s+)?windows$|^what(?:'s|\s+is)\s+open(?:\s+on\s+my\s+pc)?\??$/i.test(
      lower
    )
  ) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'list_windows', summary: 'List active desktop windows', risk_level: 'LOW' }],
    };
  }

  const mYt = clean.match(/^(?:play|search)\s+(.+?)\s+on\s+youtube$/i) || clean.match(/^youtube\s+(.+)$/i);
  if (mYt) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'play_youtube',
          command: mYt[1].trim(),
          summary: `Play '${mYt[1].trim()}' on YouTube`,
          risk_level: 'LOW',
        },
      ],
    };
  }
  if (/^(?:open|launch|start)\s+youtube$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'play_youtube', command: '', summary: 'Open YouTube', risk_level: 'LOW' }],
    };
  }

  const mSpot = clean.match(/^(?:play|search)\s+(.+?)\s+on\s+spotify$/i) || clean.match(/^spotify\s+(.+)$/i);
  if (mSpot) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'play_spotify',
          command: mSpot[1].trim(),
          summary: `Play '${mSpot[1].trim()}' on Spotify`,
          risk_level: 'LOW',
        },
      ],
    };
  }
  if (/^(?:open|launch|start)\s+spotify$/i.test(lower)) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'play_spotify', command: '', summary: 'Open Spotify', risk_level: 'LOW' }],
    };
  }

  const mVol = lower.match(
    /^(?:(?:turn|set)\s+)?volume\s+(up|down|mute|unmute|to\s+\d+%?|\d+%?)$|^(mute|unmute)(?:\s+(?:volume|sound|audio|pc))?$/i
  );
  if (mVol) {
    const rawVol = (mVol[1] || mVol[2] || '').replace(/^to\s+/i, '').trim();
    const numMatch = rawVol.match(/\d+/);
    const volCmd = numMatch ? 'set' : rawVol;
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'volume_control',
          command: volCmd,
          summary: numMatch ? `Set volume to ${numMatch[0]}%` : `Volume ${volCmd}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mMedia = lower.match(/^(play|pause|resume|next(?:\s+track|\s+song)?|prev(?:ious)?(?:\s+track|\s+song)?|stop\s+music)$/i);
  if (mMedia) {
    const raw = mMedia[1].split(/\s+/)[0];
    const mapped = raw === 'resume' ? 'play' : raw;
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'media_control', command: mapped, summary: `Media ${mapped}`, risk_level: 'LOW' }],
    };
  }

  const mOpen = clean.match(/^(?:open|launch|start|run)\s+([a-zA-Z0-9 ._\-]+)$/i);
  if (
    mOpen &&
    !['voice', 'janitor', 'local', 'cloud'].some((k) => mOpen[1].toLowerCase().includes(k))
  ) {
    const appName = mOpen[1].trim();
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'open_app', command: appName, summary: `Open ${appName}`, risk_level: 'LOW' }],
    };
  }

  const mClose = clean.match(/^(?:close|quit|kill|exit)\s+(?:window\s+)?([a-zA-Z0-9 ._\-]+)$/i);
  if (mClose && !['voice'].includes(mClose[1].toLowerCase().trim())) {
    const winName = mClose[1].trim();
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [{ action: 'close_window', command: winName, summary: `Close ${winName}`, risk_level: 'LOW' }],
    };
  }

  const mListFiles = clean.match(
    /^(?:list|show)\s+(?:files|folders)(?:\s+(?:in|on)\s+(?:my\s+)?(.+))?$|^what(?:'s|\s+is)\s+on\s+my\s+(desktop|downloads|documents)\??$/i
  );
  if (mListFiles) {
    const targetPath = (mListFiles[1] || mListFiles[2] || 'Desktop').trim();
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'list_files',
          target_path: targetPath,
          summary: `List files in ${targetPath}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mCreateFolder = clean.match(
    /^(?:create|make)\s+(?:a\s+)?folder\s+(?:named\s+|called\s+)?['"]?([^'"]+?)['"]?(?:\s+(?:on|in)\s+(?:my\s+)?(.+))?$/i
  );
  if (mCreateFolder) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'create_file_folder',
          folder_name: mCreateFolder[1].trim(),
          target_path: mCreateFolder[2] ? mCreateFolder[2].trim() : 'Desktop',
          summary: `Create folder ${mCreateFolder[1].trim()}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mZip = clean.match(/^(?:zip|compress)\s+['"]?(.+?)['"]?$/i);
  if (mZip) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'create_zip',
          target_path: mZip[1].trim(),
          summary: `Zip ${mZip[1].trim()}`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  const mType = clean.match(/^type\s+(.+)$/i);
  if (mType) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'gui_type',
          command: mType[1].trim(),
          summary: `Type text on desktop`,
          risk_level: 'LOW',
        },
      ],
    };
  }

  // 11. High-risk explicit delete commands (approval flow)
  const mDelFolder = clean.match(/^delete\s+(?:the\s+)?folder\s+['"]?([a-zA-Z0-9_\-\s\\/:.]+?)['"]?$/i);
  if (mDelFolder) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'delete_folder',
          folder_name: mDelFolder[1].trim(),
          summary: `Delete folder ${mDelFolder[1].trim()}`,
          risk_level: 'HIGH',
        },
      ],
    };
  }

  const mDelFile = clean.match(/^delete\s+(?:the\s+)?file\s+['"]?([a-zA-Z0-9_\-\s\\/:.]+?)['"]?$/i);
  if (mDelFile) {
    return {
      is_chat: false,
      chat_reply: null,
      tasks: [
        {
          action: 'delete_file',
          file_name: mDelFile[1].trim(),
          summary: `Delete file ${mDelFile[1].trim()}`,
          risk_level: 'HIGH',
        },
      ],
    };
  }

  // 11. Autonomy / Complex planning mode
  if (autonomyMode) {
    return { is_complex: true, tasks: [] };
  }

  // 12. LLM Routing fallback
  const providers = getConfiguredProviders();
  const activeMode = (memory.getFact('active_model_mode') || 'CLOUD').toUpperCase();

  // If no keys configured for cloud mode and not LOCAL, respond cleanly without crashing
  const hasKeyForMode =
    (activeMode === 'CLOUD' || activeMode === 'API1' || activeMode === 'API2')
      ? providers.gemini
      : activeMode === 'OPENROUTER'
        ? providers.openrouter
        : activeMode === 'GROQ'
          ? providers.groq
          : true;

  if (!hasKeyForMode) {
    return {
      is_chat: true,
      chat_reply: `Running in fast-path mode (${activeMode} API key not configured in environment). Try: "add buy milk to my todo list", "remind me to call Alex at 5pm", "take a note: Idea - build voice island", "run janitor", "list projects", or "switch to local".`,
      tasks: [],
    };
  }

  try {
    const { text, fallbackFrom } = await generate({
      prompt: `User: ${clean}`,
      systemInstruction: getSystemPrompt(userId),
      responseMimeType:
        activeMode === 'CLOUD' || activeMode === 'API1' || activeMode === 'API2' || activeMode === 'LOCAL'
          ? 'application/json'
          : undefined,
      role: 'nlp',
    });
    const parsed = cleanJsonResponse(text);
    if (parsed.is_chat && !parsed.chat_reply) {
      parsed.chat_reply = 'Got it.';
    }
    if (fallbackFrom === 'LOCAL' && parsed.is_chat && parsed.chat_reply) {
      parsed.chat_reply = `${parsed.chat_reply}\n\n(Note: Local qwen2.5:7b isn't connected yet — answered via Cloud. Download and run pc-bridge.mjs from the Telegram & System tab on your Windows PC to use your local 7B model and full desktop access.)`;
    }
    return parsed;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    return {
      is_chat: true,
      chat_reply: `⚠️ ${activeMode} engine unavailable (${msg}). Say "switch to cloud" or "switch to openrouter" or use built-in todo/reminder/note/janitor commands.`,
      tasks: [],
    };
  }
}
