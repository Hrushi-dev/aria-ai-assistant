// Port of aria-core/main_daemon.py — Node.js Telegram Bot API long-polling daemon
// Runs automatically whenever TELEGRAM_BOT_TOKEN is provided in environment variables.

import { parseUserCommand, type AriaTask } from './intentParser.ts';
import { executeTool } from './toolExecutor.ts';
import { getConfiguredProviders } from './llmRouter.ts';
import * as memory from './memoryStore.ts';
import * as janitor from './janitor.ts';
import * as pcBridge from './pcBridge.ts';
import * as workspace from './workspaceService.ts';

export interface TelegramDaemonStatus {
  configured: boolean;
  running: boolean;
  botUsername: string | null;
  botId: number | null;
  allowedUserIdConfigured: boolean;
  lastPollAt: string | null;
  lastError: string | null;
  updatesProcessed: number;
}

const state: TelegramDaemonStatus = {
  configured: false,
  running: false,
  botUsername: null,
  botId: null,
  allowedUserIdConfigured: false,
  lastPollAt: null,
  lastError: null,
  updatesProcessed: 0,
};

const pendingApprovals = new Map<string, AriaTask>();
let pollingActive = false;
let pollOffset = 0;

function getToken(): string {
  return (process.env.TELEGRAM_BOT_TOKEN || '')
    .trim()
    .replace(/^["']|["']$/g, '')
    .replace(/^bot(?=\d+:)/i, '');
}

function getAllowedUserId(): number {
  const raw = Number(process.env.MY_TELEGRAM_USER_ID || '0');
  return Number.isFinite(raw) ? raw : 0;
}

async function tgCall(method: string, body?: Record<string, unknown>) {
  const token = getToken();
  if (!token) throw new Error('TELEGRAM_BOT_TOKEN not configured');
  const res = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(30000),
  });
  const data = (await res.json()) as { ok: boolean; result?: unknown; description?: string };
  if (!data.ok) {
    const desc = data.description || `Telegram API ${method} failed`;
    if (desc === 'Not Found' || desc === 'Unauthorized') {
      throw new Error(`Invalid or revoked TELEGRAM_BOT_TOKEN (${desc}). Verify the BotFather token in environment secrets.`);
    }
    throw new Error(desc);
  }
  return data.result;
}

async function sendMessage(
  chatId: number,
  text: string,
  replyMarkup?: Record<string, unknown>
) {
  await tgCall('sendMessage', {
    chat_id: chatId,
    text: text.slice(0, 4096),
    ...(replyMarkup ? { reply_markup: replyMarkup } : {}),
  });
}

async function sendChatAction(chatId: number, action: 'typing' | 'upload_photo' = 'typing') {
  await tgCall('sendChatAction', { chat_id: chatId, action }).catch(() => {});
}

async function sendPhotoBase64(chatId: number, base64Png: string, caption?: string) {
  const token = getToken();
  if (!token) return;
  const buf = Buffer.from(base64Png, 'base64');
  const form = new FormData();
  form.append('chat_id', String(chatId));
  if (caption) form.append('caption', caption.slice(0, 1024));
  form.append('photo', new Blob([buf], { type: 'image/png' }), `screenshot_${Date.now()}.png`);

  const res = await fetch(`https://api.telegram.org/bot${token}/sendPhoto`, {
    method: 'POST',
    body: form,
    signal: AbortSignal.timeout(30000),
  });
  const data = (await res.json()) as { ok: boolean; description?: string };
  if (!data.ok) {
    throw new Error(data.description || 'Telegram sendPhoto failed');
  }
}

async function withTyping<T>(chatId: number, fn: () => Promise<T>): Promise<T> {
  await sendChatAction(chatId, 'typing');
  const timer = setInterval(() => {
    void sendChatAction(chatId, 'typing');
  }, 4000);
  try {
    return await fn();
  } finally {
    clearInterval(timer);
  }
}

function syncModelForMode(mode: string) {
  memory.setFact('active_model_mode', mode);
  if (mode === 'LOCAL') {
    memory.setFact('active_llm_model', process.env.OLLAMA_MODEL || 'qwen2.5:7b');
  } else if (mode === 'CLOUD' || mode === 'API1' || mode === 'API2') {
    memory.setFact('active_llm_model', 'gemini-4-hydrogen');
  } else if (mode === 'OPENROUTER') {
    memory.setFact('active_llm_model', process.env.OPENROUTER_DEFAULT_MODEL || 'cohere/north-mini-code:free');
  } else if (mode === 'GROQ') {
    memory.setFact('active_llm_model', 'llama-3.3-70b-versatile');
  }
}

function isAuthorized(userId?: number): boolean {
  const allowed = getAllowedUserId();
  if (!allowed) return true; // If MY_TELEGRAM_USER_ID is unset, allow testing from owner chat
  return userId === allowed;
}

async function handleTextCommand(chatId: number, userId: number, text: string) {
  const trimmed = text.trim();
  const lower = trimmed.toLowerCase();

  try {
    await withTyping(chatId, async () => {
      if (lower === '/ping') {
        await sendMessage(chatId, '🏓 Pong! Aria Node.js daemon is alive and responding.');
        return;
      }

      if (lower === '/start' || lower === '/wake' || lower === '/online') {
        const mode = memory.getFact('active_model_mode') || 'CLOUD';
        const model = memory.getFact('active_llm_model') || 'gemini-4-hydrogen';
        const bridge = pcBridge.getBridgeStatus();
        await sendMessage(
          chatId,
          `🚀 ARIA SYSTEM ONLINE\n` +
            `• Engine: ${mode} (${model})\n` +
            `• Windows PC Bridge: ${bridge.connected ? `🟢 Connected (${bridge.hostname})` : '⚪ Offline (run pc-bridge.mjs)'}\n` +
            `• Obsidian Memory: Connected\n` +
            `• Commands: /status, /switch cloud|local|openrouter|groq, /clean, /ping`
        );
        return;
      }

      if (lower === '/status') {
        const mode = memory.getFact('active_model_mode') || 'CLOUD';
        const model = memory.getFact('active_llm_model') || 'gemini-4-hydrogen';
        const providers = getConfiguredProviders();
        const bridge = pcBridge.getBridgeStatus();
        const ws = workspace.getWorkspaceStatus();
        await sendMessage(
          chatId,
          `⚡ Aria System Status\n` +
            `• Mode: ${mode}\n` +
            `• Model: ${model}\n` +
            `• Windows PC Bridge: ${bridge.connected ? `🟢 Connected (${bridge.hostname})` : '⚪ Offline'}\n` +
            `• Local PC Ollama: ${bridge.ollamaAvailable ? `✅ Online (${bridge.ollamaModels.join(', ') || 'ready'})` : '⚪ Offline'}\n` +
            `• Gmail & Calendar: ${ws.connected ? `✅ Connected (${ws.email || 'Google'})` : '⚪ Sign in via Web Console'}\n` +
            `• Gemini Key: ${providers.gemini ? '✅ Set' : '❌ Missing'}\n` +
            `• Groq Key: ${providers.groq ? '✅ Set' : '❌ Missing'}\n` +
            `• OpenRouter Key: ${providers.openrouter ? '✅ Set' : '❌ Missing'}\n` +
            `• Todos: ${memory.getTodos('pending').length} pending`
        );
        return;
      }

      if (lower.startsWith('/switch')) {
        const arg = lower.split(/\s+/)[1];
        const modeMap: Record<string, string> = {
          cloud: 'CLOUD',
          api1: 'API1',
          api2: 'API2',
          local: 'LOCAL',
          ollama: 'LOCAL',
          groq: 'GROQ',
          openrouter: 'OPENROUTER',
        };
        const next = arg ? modeMap[arg] : null;
        if (!next) {
          const curr = memory.getFact('active_model_mode') || 'CLOUD';
          await sendMessage(chatId, `Current engine: ${curr}\nUsage: /switch cloud | local | groq | openrouter`);
          return;
        }
        syncModelForMode(next);
        await sendMessage(chatId, `✅ Switched engine to: ${next} (${memory.getFact('active_llm_model')})`);
        return;
      }

      if (lower.startsWith('/clean') || lower.startsWith('/janitor')) {
        const goal = trimmed.split(/\s+/).slice(1).join(' ') || 'Safe cache cleanup';
        const plan = await janitor.generateJanitorPlan(goal);
        const live = pcBridge.isBridgeConnected();
        const session = await janitor.executeJanitorPlanLive(plan, false);
        await sendMessage(
          chatId,
          `🧹 Janitor Complete! Reclaimed ${session.totalReclaimedGb} GB ${live ? '(live on your PC)' : '(simulated)'}\n` +
            session.results.map((r) => `${r.status_icon} ${r.action_summary}`).join('\n')
        );
        return;
      }

      // Proactive memory triggers
      const uidStr = String(userId);
      for (const trig of memory.getTriggers()) {
        if (lower.includes(trig.triggerPhrase)) {
          await sendMessage(chatId, `🔔 Trigger Fired (${trig.triggerPhrase}): ${trig.payload}`);
          return;
        }
      }

      memory.addMessage(uidStr, 'user', trimmed);
      const intent = await parseUserCommand(trimmed, uidStr);

      if (intent.is_model_switch && intent.target_mode) {
        syncModelForMode(intent.target_mode);
        const reply = `🔄 Model Mode Updated! Aria is now running on: ${intent.target_mode} (${memory.getFact('active_llm_model')})`;
        memory.addMessage(uidStr, 'assistant', reply);
        await sendMessage(chatId, reply);
        return;
      }

      if (intent.is_chat || !intent.tasks?.length) {
        const reply = intent.chat_reply || 'Hey, what’s up?';
        memory.addMessage(uidStr, 'assistant', reply);
        await sendMessage(chatId, reply);
        return;
      }

      const lowRisk = intent.tasks.filter((t) => t.risk_level !== 'HIGH');
      const highRisk = intent.tasks.filter((t) => t.risk_level === 'HIGH');

      for (const task of lowRisk) {
        const res = await executeTool(task, uidStr);
        memory.logAudit(uidStr, task.action, 'LOW', task.summary, 'AUTO_EXECUTED', res.output);
        memory.addMessage(uidStr, 'assistant', res.output);
        if (res.screenshotBase64) {
          await sendChatAction(chatId, 'upload_photo');
          await sendPhotoBase64(chatId, res.screenshotBase64, res.output);
        } else {
          await sendMessage(chatId, res.output);
        }
      }

      for (const task of highRisk) {
        const taskId = Math.random().toString(36).slice(2, 10);
        pendingApprovals.set(taskId, task);
        await sendMessage(
          chatId,
          `⚠️ Action Pending Approval:\n• Action: ${task.action}\n• Summary: ${task.summary}`,
          {
            inline_keyboard: [
              [
                { text: '✅ Approve', callback_data: `app_${taskId}` },
                { text: '❌ Reject', callback_data: `rej_${taskId}` },
              ],
            ],
          }
        );
      }
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    state.lastError = msg;
    await sendMessage(chatId, `⚠️ Aria hit an error: ${msg}`).catch(() => {});
  }
}

async function handleCallbackQuery(cq: {
  id: string;
  from?: { id: number };
  message?: { chat: { id: number }; message_id: number };
  data?: string;
}) {
  await tgCall('answerCallbackQuery', { callback_query_id: cq.id }).catch(() => {});
  if (!cq.data || !cq.message) return;
  if (!isAuthorized(cq.from?.id)) return;

  const [kind, taskId] = cq.data.split('_');
  const task = pendingApprovals.get(taskId);
  if (!task) {
    await sendMessage(cq.message.chat.id, '⚠️ Task expired or already processed.');
    return;
  }
  pendingApprovals.delete(taskId);

  if (kind === 'app') {
    const res = await executeTool(task, String(cq.from?.id ?? 'tg'));
    memory.logAudit('tg', task.action, 'HIGH', task.summary, 'APPROVED_EXECUTED', res.output);
    if (res.screenshotBase64) {
      await sendPhotoBase64(cq.message.chat.id, res.screenshotBase64, `🚀 Approved!\n${res.output}`);
    } else {
      await sendMessage(cq.message.chat.id, `🚀 Approved!\n${res.output}`);
    }
  } else {
    memory.logAudit('tg', task.action, 'HIGH', task.summary, 'USER_REJECTED');
    await sendMessage(cq.message.chat.id, '🛑 Rejected. Task cancelled.');
  }
}

export async function verifyTelegramBot(): Promise<TelegramDaemonStatus> {
  const token = getToken();
  state.configured = Boolean(token);
  state.allowedUserIdConfigured = getAllowedUserId() > 0;

  if (!token) {
    state.running = false;
    state.botUsername = null;
    state.botId = null;
    state.lastError = 'TELEGRAM_BOT_TOKEN is not set in environment variables.';
    return { ...state };
  }

  try {
    const me = (await tgCall('getMe')) as { id: number; username?: string };
    state.botId = me.id;
    state.botUsername = me.username ?? null;
    state.lastError = null;
  } catch (err) {
    state.lastError = err instanceof Error ? err.message : String(err);
    state.running = false;
  }
  return { ...state };
}

export async function startTelegramDaemon(): Promise<TelegramDaemonStatus> {
  const check = await verifyTelegramBot();
  if (!check.configured || check.lastError) {
    return check;
  }
  if (pollingActive) {
    return { ...state };
  }

  pollingActive = true;
  state.running = true;

  const pollLoop = async () => {
    while (pollingActive) {
      try {
        state.lastPollAt = new Date().toISOString();
        const updates = (await tgCall('getUpdates', {
          offset: pollOffset,
          timeout: 20,
          allowed_updates: ['message', 'callback_query'],
        })) as Array<{
          update_id: number;
          message?: { chat: { id: number; type: string }; from?: { id: number }; text?: string };
          callback_query?: {
            id: string;
            from?: { id: number };
            message?: { chat: { id: number }; message_id: number };
            data?: string;
          };
        }>;

        for (const upd of updates) {
          pollOffset = upd.update_id + 1;
          state.updatesProcessed += 1;

          if (upd.callback_query) {
            await handleCallbackQuery(upd.callback_query);
          } else if (upd.message?.text && upd.message.chat.type === 'private') {
            if (isAuthorized(upd.message.from?.id)) {
              await handleTextCommand(
                upd.message.chat.id,
                upd.message.from?.id ?? 0,
                upd.message.text
              );
            }
          }
        }
        state.lastError = null;
      } catch (err) {
        state.lastError = err instanceof Error ? err.message : String(err);
        await new Promise((r) => setTimeout(r, 4000));
      }
    }
  };

  void pollLoop();
  return { ...state };
}

export function stopTelegramDaemon(): TelegramDaemonStatus {
  pollingActive = false;
  state.running = false;
  return { ...state };
}

export function getTelegramStatus(): TelegramDaemonStatus {
  state.configured = Boolean(getToken());
  state.allowedUserIdConfigured = getAllowedUserId() > 0;
  return { ...state };
}
