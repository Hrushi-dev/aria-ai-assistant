// Port of aria-core/obsidian_memory.py & memory_store.py using in-memory Maps/Arrays

export interface TodoItem {
  id: string;
  task: string;
  completed: boolean;
  createdAt: string;
  completedAt?: string;
}

export interface ReminderItem {
  id: string;
  text: string;
  dueTime: string;
  active: boolean;
  createdAt: string;
  dismissedAt?: string;
}

export interface NoteItem {
  title: string;
  content: string;
  createdAt: string;
  updatedAt: string;
}

export interface TriggerItem {
  id: string;
  triggerPhrase: string;
  payload: string;
  createdAt: string;
}

export interface AuditEntry {
  id: string;
  timestamp: string;
  userId: string;
  action: string;
  risk: string;
  status: string;
  summary: string;
  output?: string;
}

export interface ConversationMessage {
  role: 'user' | 'assistant';
  message: string;
  timestamp: string;
}

export interface EngineMetric {
  tokensConsumed: number;
  statusCode: number;
  latencyMs: number;
  consecutiveFailures: number;
  cooldownTimestamp: number;
}

export interface AgentPlanRecord {
  goalId: string;
  plan: unknown;
  stepStates: Record<string, string>;
  executionHistory: string[];
  createdAt: string;
}

const PROFILE_KEYS = new Set([
  'user_name',
  'user_nickname',
  'preferred_language',
  'active_model_mode',
  'active_llm_model',
  'last_inference_engine',
  'last_opened_app',
  'user_timezone',
  'obsidian_connected',
]);

const nowStr = () => new Date().toISOString().replace('T', ' ').slice(0, 19);
const uid = () => Math.random().toString(36).slice(2, 10);

const facts = new Map<string, string>([
  ['active_model_mode', 'CLOUD'],
  ['active_llm_model', 'gemini-4-hydrogen'],
  ['obsidian_connected', 'true'],
  ['ag_orchestrator_active', 'False'],
  ['user_name', 'User'],
]);

const todos: TodoItem[] = [
  {
    id: uid(),
    task: 'Review Aria web console & test Obsidian memory sync',
    completed: false,
    createdAt: nowStr(),
  },
];

const reminders: ReminderItem[] = [
  {
    id: uid(),
    text: 'Check Aria Janitor disk policy rules',
    dueTime: nowStr().slice(0, 16),
    active: true,
    createdAt: nowStr(),
  },
];

const notes = new Map<string, NoteItem>([
  [
    '00 - Home',
    {
      title: '00 - Home',
      content:
        'Aria Vault Home — Connected in-memory Obsidian-compatible Markdown store for facts, todos, reminders, notes, triggers, and audit logs.',
      createdAt: nowStr(),
      updatedAt: nowStr(),
    },
  ],
]);

const triggers: TriggerItem[] = [];
const auditLogs: AuditEntry[] = [];
const conversations = new Map<string, ConversationMessage[]>();
const engineMetrics = new Map<string, EngineMetric>();
const agentPlans = new Map<string, AgentPlanRecord>();

export function getFact(key: string): string | null {
  const val = facts.get(key.trim());
  if (!val || val === 'None') return null;
  return val;
}

export function getAllFacts(): Record<string, string> {
  return Object.fromEntries(facts.entries());
}

export function setFact(key: string, value: string | null): void {
  const k = key.trim();
  if (value === null || value === undefined) {
    facts.delete(k);
  } else {
    facts.set(k, String(value).trim());
  }
}

export function addMessage(userId: string, role: 'user' | 'assistant', message: string): void {
  const list = conversations.get(userId) ?? [];
  list.push({ role, message, timestamp: nowStr() });
  if (list.length > 100) list.shift();
  conversations.set(userId, list);
}

export function getRecentHistory(userId: string, limit = 6): string {
  const list = conversations.get(userId) ?? [];
  if (list.length === 0) return 'No prior conversation history today.';
  return list
    .slice(-limit)
    .map((m) => `${m.role === 'user' ? 'User' : 'Aria'}: ${m.message}`)
    .join('\n');
}

export function getConversationMessages(userId: string): ConversationMessage[] {
  return [...(conversations.get(userId) ?? [])];
}

export function addTodo(taskText: string): { ok: boolean; message: string; item?: TodoItem } {
  const cleanTask = taskText.trim().replace(/^-\s*\[\s*\]\s*/, '').trim();
  if (!cleanTask) {
    return { ok: false, message: '⚠️ Task description cannot be empty.' };
  }
  const item: TodoItem = {
    id: uid(),
    task: cleanTask,
    completed: false,
    createdAt: nowStr(),
  };
  todos.unshift(item);
  return { ok: true, message: `✅ Added to your Obsidian Todo list:\n• - [ ] ${cleanTask}`, item };
}

export function getTodos(statusFilter: 'all' | 'pending' | 'completed' = 'pending'): TodoItem[] {
  if (statusFilter === 'pending') return todos.filter((t) => !t.completed);
  if (statusFilter === 'completed') return todos.filter((t) => t.completed);
  return [...todos];
}

export function completeTodo(taskQuery: string): { ok: boolean; message: string } {
  const q = taskQuery.toLowerCase().trim();
  const target = todos.find((t) => !t.completed && t.task.toLowerCase().includes(q));
  if (!target) {
    return { ok: false, message: `🔍 No pending task found matching '${taskQuery}'.` };
  }
  target.completed = true;
  target.completedAt = nowStr().slice(0, 16);
  return { ok: true, message: `🎉 Task Completed!\n• - [x] ${target.task}` };
}

export function removeTodo(taskQuery: string): { ok: boolean; message: string } {
  const q = taskQuery.toLowerCase().trim();
  const idx = todos.findIndex(
    (t) => t.id === taskQuery || t.task.toLowerCase().includes(q)
  );
  if (idx === -1) {
    return { ok: false, message: `🔍 No task found matching '${taskQuery}' to delete.` };
  }
  const [removed] = todos.splice(idx, 1);
  return { ok: true, message: `🗑️ Deleted from Obsidian Todo list:\n• ${removed.task}` };
}

export function addReminder(
  reminderText: string,
  dueTime?: string | null
): { ok: boolean; message: string; item: ReminderItem } {
  const cleanText = reminderText.trim();
  const due = dueTime || nowStr().slice(0, 16);
  const item: ReminderItem = {
    id: uid(),
    text: cleanText,
    dueTime: due,
    active: true,
    createdAt: nowStr(),
  };
  reminders.unshift(item);
  return {
    ok: true,
    message: `⏰ Reminder Saved to Obsidian!\n• [${due}] ${cleanText}`,
    item,
  };
}

export function getReminders(activeOnly = true): ReminderItem[] {
  return activeOnly ? reminders.filter((r) => r.active) : [...reminders];
}

export function dismissReminder(query: string): { ok: boolean; message: string } {
  const q = query.toLowerCase().trim();
  const target = reminders.find(
    (r) => r.active && (r.id === query || r.text.toLowerCase().includes(q))
  );
  if (!target) {
    return { ok: false, message: `🔍 No active reminder found matching '${query}'.` };
  }
  target.active = false;
  target.dismissedAt = nowStr().slice(0, 16);
  return { ok: true, message: `🔕 Dismissed Reminder:\n• [${target.dueTime}] ${target.text}` };
}

export function saveNote(title: string, content: string): { ok: boolean; message: string; note: NoteItem } {
  const cleanTitle =
    title
      .replace(/[^a-zA-Z0-9 \-_]/g, '')
      .trim() || 'Quick Note';
  const existing = notes.get(cleanTitle);
  const ts = nowStr();
  if (!existing) {
    const note: NoteItem = {
      title: cleanTitle,
      content: content.trim(),
      createdAt: ts,
      updatedAt: ts,
    };
    notes.set(cleanTitle, note);
    return { ok: true, message: `📝 Created note in Obsidian: Notes/${cleanTitle}.md`, note };
  }
  existing.content = `${existing.content}\n\n### Updated [${ts}]\n${content.trim()}`;
  existing.updatedAt = ts;
  return { ok: true, message: `📝 Updated note in Obsidian: Notes/${cleanTitle}.md`, note: existing };
}

export function readNote(noteName: string): NoteItem | null {
  const clean = noteName.trim().toLowerCase().replace(/\.md$/, '');
  for (const [key, note] of notes.entries()) {
    if (key.toLowerCase() === clean || key.toLowerCase().includes(clean)) {
      return note;
    }
  }
  return null;
}

export function listNotes(): NoteItem[] {
  return Array.from(notes.values());
}

export function searchVault(query: string, maxResults = 5): Array<{ note: string; snippet: string }> {
  const q = query.toLowerCase().trim();
  const results: Array<{ note: string; snippet: string }> = [];
  for (const note of notes.values()) {
    if (note.title.toLowerCase().includes(q) || note.content.toLowerCase().includes(q)) {
      results.push({
        note: `${note.title}.md`,
        snippet: note.content.slice(0, 220),
      });
      if (results.length >= maxResults) break;
    }
  }
  return results;
}

export function setTrigger(triggerPhrase: string, payload: string): TriggerItem {
  const item: TriggerItem = {
    id: uid(),
    triggerPhrase: triggerPhrase.trim().toLowerCase(),
    payload: payload.trim(),
    createdAt: nowStr().slice(0, 16),
  };
  triggers.push(item);
  return item;
}

export function getTriggers(): TriggerItem[] {
  return [...triggers];
}

export function logAudit(
  userId: string,
  action: string,
  risk: string,
  summary: string,
  status: string,
  output?: string
): AuditEntry {
  const entry: AuditEntry = {
    id: uid(),
    timestamp: nowStr(),
    userId,
    action,
    risk,
    status,
    summary,
    output,
  };
  auditLogs.unshift(entry);
  if (auditLogs.length > 200) auditLogs.pop();
  return entry;
}

export function getAuditLogs(limit = 50): AuditEntry[] {
  return auditLogs.slice(0, limit);
}

export function getEngineMetric(provider: string): EngineMetric | null {
  return engineMetrics.get(provider) ?? null;
}

export function updateEngineMetric(
  provider: string,
  tokens: number,
  statusCode: number,
  latencyMs: number,
  consecutiveFailures: number,
  cooldownTimestamp: number
): void {
  const curr = engineMetrics.get(provider) ?? {
    tokensConsumed: 0,
    statusCode: 200,
    latencyMs: 0,
    consecutiveFailures: 0,
    cooldownTimestamp: 0,
  };
  engineMetrics.set(provider, {
    tokensConsumed: curr.tokensConsumed + tokens,
    statusCode,
    latencyMs,
    consecutiveFailures,
    cooldownTimestamp,
  });
}

export function setAgentPlan(
  goalId: string,
  plan: unknown,
  stepStates: Record<string, string>,
  executionHistory: string[]
): void {
  agentPlans.set(goalId, {
    goalId,
    plan,
    stepStates,
    executionHistory,
    createdAt: nowStr(),
  });
}

export function getAgentPlan(goalId: string): AgentPlanRecord | null {
  return agentPlans.get(goalId) ?? null;
}

export function renderObsidianMarkdown(section: 'todos' | 'reminders' | 'profile' | 'audit' | 'triggers'): string {
  if (section === 'todos') {
    const pending = todos.filter((t) => !t.completed).map((t) => `- [ ] ${t.task}`);
    const done = todos
      .filter((t) => t.completed)
      .map((t) => `- [x] ${t.task} *(completed ${t.completedAt ?? ''})*`);
    return `# 📋 Personal Todo List\n\n## ⏳ Pending Tasks\n${pending.join('\n') || '_None_'}\n\n## ✅ Completed Tasks\n${done.join('\n') || '_None_'}`;
  }
  if (section === 'reminders') {
    const active = reminders.filter((r) => r.active).map((r) => `- [ ] \`[${r.dueTime}]\` ${r.text}`);
    const dismissed = reminders
      .filter((r) => !r.active)
      .map((r) => `- [x] \`[${r.dueTime}]\` ${r.text} *(dismissed ${r.dismissedAt ?? ''})*`);
    return `# ⏰ Personal Reminders\n\n## 🔔 Active Reminders\n${active.join('\n') || '_None_'}\n\n## 🔕 Dismissed Reminders\n${dismissed.join('\n') || '_None_'}`;
  }
  if (section === 'profile') {
    const rows = Array.from(facts.entries())
      .filter(([k]) => PROFILE_KEYS.has(k) || !k.startsWith('ag_'))
      .map(([k, v]) => `| **\`${k}\`** | \`${v}\` |`);
    return `# 👤 User Profile & Core Facts\n\n| Key | Value |\n| :--- | :--- |\n${rows.join('\n')}`;
  }
  if (section === 'triggers') {
    const rows = triggers.map((t) => `| **\`${t.triggerPhrase}\`** | ${t.payload} | \`${t.createdAt}\` |`);
    return `# ⚡ Proactive Memory Triggers\n\n| Trigger Phrase | Response | Created |\n| :--- | :--- | :--- |\n${rows.join('\n')}`;
  }
  const rows = auditLogs
    .slice(0, 30)
    .map((a) => `| \`${a.timestamp}\` | **\`${a.action}\`** | \`${a.risk}\` | \`${a.status}\` | ${a.summary} |`);
  return `# 🛡️ Security & Tool Audit Log\n\n| Timestamp | Action | Risk | Status | Summary |\n| :--- | :--- | :--- | :--- | :--- |\n${rows.join('\n')}`;
}
