import dotenv from 'dotenv';
dotenv.config({ override: true });
import express from 'express';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as memory from './src/memoryStore.ts';
import { parseUserCommand, type AriaTask } from './src/intentParser.ts';
import { executeTool, PROJECT_REGISTRY } from './src/toolExecutor.ts';
import { generatePlan, formatScopeCard, type ExecutionPlan } from './src/planner.ts';
import { getConfiguredProviders } from './src/llmRouter.ts';
import * as janitor from './src/janitor.ts';
import * as telegramDaemon from './src/telegramDaemon.ts';
import * as pcBridge from './src/pcBridge.ts';
import * as workspace from './src/workspaceService.ts';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const app = express();
const PORT = Number(process.env.PORT || 3000);
const HOST = '0.0.0.0';

app.set('trust proxy', 1);
app.use(express.json({ limit: '12mb' }));
app.use(express.static(path.join(__dirname, 'public')));

const pendingTaskApprovals = new Map<string, AriaTask>();
const pendingPlanApprovals = new Map<string, ExecutionPlan>();

// ─── Health & Status ────────────────────────────────────────────────────────
app.get('/api/status', async (_req, res) => {
  const mode = memory.getFact('active_model_mode') || 'CLOUD';
  const model = memory.getFact('active_llm_model') || 'gemini-4-hydrogen';
  const providers = getConfiguredProviders();
  const tg = telegramDaemon.getTelegramStatus();
  const bridge = pcBridge.getBridgeStatus();
  const googleWorkspace = workspace.getWorkspaceStatus();

  res.json({
    ok: true,
    mode,
    model,
    providers,
    telegram: tg,
    bridge,
    workspace: googleWorkspace,
    memoryCounts: {
      facts: Object.keys(memory.getAllFacts()).length,
      todosPending: memory.getTodos('pending').length,
      todosTotal: memory.getTodos('all').length,
      remindersActive: memory.getReminders(true).length,
      notes: memory.listNotes().length,
      triggers: memory.getTriggers().length,
      auditLogs: memory.getAuditLogs(200).length,
    },
    projects: PROJECT_REGISTRY,
    timestamp: new Date().toISOString(),
  });
});

// ─── Engine Switching (used by Dynamic Island voice & UI toggle) ────────────
app.post('/api/engine', (req, res) => {
  const rawMode = String(req.body?.mode || '').toUpperCase().trim();
  const allowed = ['CLOUD', 'LOCAL', 'API1', 'API2', 'OPENROUTER', 'GROQ'];
  if (!allowed.includes(rawMode)) {
    return res.status(400).json({ error: `Unsupported mode '${rawMode}'. Allowed: ${allowed.join(', ')}` });
  }
  memory.setFact('active_model_mode', rawMode);
  if (rawMode === 'LOCAL') {
    memory.setFact('active_llm_model', 'qwen2.5:7b');
  } else if (rawMode === 'CLOUD' || rawMode === 'API1' || rawMode === 'API2') {
    memory.setFact('active_llm_model', 'gemini-4-hydrogen');
  } else if (rawMode === 'OPENROUTER') {
    memory.setFact('active_llm_model', process.env.OPENROUTER_DEFAULT_MODEL || 'cohere/north-mini-code:free');
  } else if (rawMode === 'GROQ') {
    memory.setFact('active_llm_model', 'llama-3.3-70b-versatile');
  }

  memory.logAudit('web-user', 'switch_engine', 'LOW', `Switched engine to ${rawMode}`, 'SUCCESS');
  return res.json({
    ok: true,
    mode: rawMode,
    model: memory.getFact('active_llm_model'),
  });
});

// ─── Main Aria Command Pipeline ─────────────────────────────────────────────
app.post('/api/command', async (req, res) => {
  try {
    const text = String(req.body?.text || '').trim();
    const autonomyMode = Boolean(req.body?.autonomyMode);
    const userId = 'web-user';

    if (!text) {
      return res.status(400).json({ error: 'Command text is required.' });
    }

    const lower = text.toLowerCase();

    // Check proactive memory triggers
    for (const trig of memory.getTriggers()) {
      if (lower.includes(trig.triggerPhrase)) {
        const reply = `🔔 Trigger Fired (${trig.triggerPhrase}): ${trig.payload}`;
        memory.addMessage(userId, 'user', text);
        memory.addMessage(userId, 'assistant', reply);
        return res.json({ type: 'chat', reply, mode: memory.getFact('active_model_mode') || 'CLOUD' });
      }
    }

    // Capture user name fact if stated
    const nameMatch = text.match(/(?:my name is|call me)\s+([a-zA-Z0-9_-]+)/i);
    if (nameMatch) {
      memory.setFact('user_name', nameMatch[1].trim());
    }

    memory.addMessage(userId, 'user', text);
    const intent = await parseUserCommand(text, userId, autonomyMode);

    if (intent.is_model_switch && intent.target_mode) {
      memory.setFact('active_model_mode', intent.target_mode);
      if (intent.target_mode === 'LOCAL') {
        memory.setFact('active_llm_model', process.env.OLLAMA_MODEL || 'qwen2.5:7b');
      } else if (intent.target_mode === 'CLOUD' || intent.target_mode === 'API1' || intent.target_mode === 'API2') {
        memory.setFact('active_llm_model', 'gemini-4-hydrogen');
      } else if (intent.target_mode === 'OPENROUTER') {
        memory.setFact('active_llm_model', process.env.OPENROUTER_DEFAULT_MODEL || 'cohere/north-mini-code:free');
      } else if (intent.target_mode === 'GROQ') {
        memory.setFact('active_llm_model', 'llama-3.3-70b-versatile');
      }
      const reply =
        intent.target_mode === 'LOCAL'
          ? `Switched to LOCAL mode (Ollama ${memory.getFact('active_llm_model')}).`
          : `Switched to ${intent.target_mode} mode (${memory.getFact('active_llm_model')}).`;
      memory.addMessage(userId, 'assistant', reply);
      memory.logAudit(userId, 'switch_engine', 'LOW', `Switched to ${intent.target_mode}`, 'SUCCESS');
      return res.json({
        type: 'model_switch',
        mode: intent.target_mode,
        reply,
      });
    }

    if (intent.is_complex) {
      const plan = await generatePlan(text);
      pendingPlanApprovals.set(plan.goal_id, plan);
      const card = formatScopeCard(plan);
      return res.json({
        type: 'plan_approval',
        plan,
        scopeCard: card,
        mode: memory.getFact('active_model_mode') || 'CLOUD',
      });
    }

    if (intent.is_chat || !intent.tasks?.length) {
      const reply = intent.chat_reply || 'Got it.';
      memory.addMessage(userId, 'assistant', reply);
      return res.json({
        type: 'chat',
        reply,
        mode: memory.getFact('active_model_mode') || 'CLOUD',
      });
    }

    const lowRisk = intent.tasks.filter((t) => t.risk_level !== 'HIGH');
    const highRisk = intent.tasks.filter((t) => t.risk_level === 'HIGH');

    const outputs: string[] = [];
    let uiAction: string | undefined;
    let screenshotBase64: string | undefined;

    const workspaceAuthHeader = req.header('authorization');
    for (const task of lowRisk) {
      const result = await executeTool(task, userId, workspaceAuthHeader);
      outputs.push(result.output);
      if (result.uiAction) uiAction = result.uiAction;
      if (result.screenshotBase64) screenshotBase64 = result.screenshotBase64;
      memory.logAudit(
        userId,
        task.action,
        task.risk_level || 'LOW',
        task.summary,
        result.migrated ? 'AUTO_EXECUTED' : 'PC_BRIDGE_OFFLINE',
        result.output
      );
    }

    const pendingApprovals = highRisk.map((task) => {
      const id = Math.random().toString(36).slice(2, 10);
      pendingTaskApprovals.set(id, task);
      return { id, task };
    });

    const reply = outputs.join('\n\n') || (pendingApprovals.length ? 'Approval required before executing high-risk action.' : 'Done.');
    memory.addMessage(userId, 'assistant', reply);

    return res.json({
      type: pendingApprovals.length ? 'approval_required' : 'tool_result',
      reply,
      screenshotBase64,
      pendingApprovals,
      uiAction,
      mode: memory.getFact('active_model_mode') || 'CLOUD',
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    return res.status(500).json({ error: msg });
  }
});

// ─── High-Risk Action & Plan Approvals ──────────────────────────────────────
app.post('/api/approvals/:id', async (req, res) => {
  const { id } = req.params;
  const decision = String(req.body?.decision || '').toLowerCase();

  const workspaceAuthHeader = req.header('authorization');
  const task = pendingTaskApprovals.get(id);
  if (task) {
    pendingTaskApprovals.delete(id);
    if (decision === 'approve') {
      const result = await executeTool(task, 'web-user', workspaceAuthHeader);
      memory.logAudit('web-user', task.action, 'HIGH', task.summary, 'APPROVED_EXECUTED', result.output);
      memory.addMessage('web-user', 'assistant', result.output);
      return res.json({
        ok: true,
        status: 'approved',
        reply: result.output,
        screenshotBase64: result.screenshotBase64,
      });
    }
    memory.logAudit('web-user', task.action, 'HIGH', task.summary, 'USER_REJECTED');
    return res.json({ ok: true, status: 'rejected', reply: '🛑 Action rejected and cancelled.' });
  }

  const plan = pendingPlanApprovals.get(id);
  if (plan) {
    pendingPlanApprovals.delete(id);
    if (decision === 'approve') {
      const stepLogs: string[] = [];
      for (const step of plan.steps) {
        const stepTask: AriaTask = {
          action: step.tool,
          command: String(step.params?.command || step.description || ''),
          file_name: step.params?.file_name ? String(step.params.file_name) : null,
          file_content: step.params?.file_content ? String(step.params.file_content) : null,
          summary: step.description,
          risk_level: 'LOW',
        };
        const out = await executeTool(stepTask, 'web-user', workspaceAuthHeader);
        stepLogs.push(`Step ${step.step_id} [${step.tool}]: ${out.output}`);
      }
      memory.setAgentPlan(plan.goal_id, plan, { status: 'completed' }, stepLogs);
      memory.logAudit('web-user', 'complex_plan', 'HIGH', plan.goal_description, 'APPROVED_EXECUTED');
      return res.json({ ok: true, status: 'approved', reply: stepLogs.join('\n\n') });
    }
    memory.logAudit('web-user', 'complex_plan', 'HIGH', plan.goal_description, 'USER_REJECTED');
    return res.json({ ok: true, status: 'rejected', reply: '🛑 Scope rejected. Plan cancelled.' });
  }

  return res.status(404).json({ error: 'Approval request expired or not found.' });
});

// ─── Obsidian Memory Endpoints ──────────────────────────────────────────────
app.get('/api/memory', (_req, res) => {
  res.json({
    facts: memory.getAllFacts(),
    todos: memory.getTodos('all'),
    reminders: memory.getReminders(false),
    notes: memory.listNotes(),
    triggers: memory.getTriggers(),
    auditLogs: memory.getAuditLogs(50),
    messages: memory.getConversationMessages('web-user'),
    markdown: {
      todos: memory.renderObsidianMarkdown('todos'),
      reminders: memory.renderObsidianMarkdown('reminders'),
      profile: memory.renderObsidianMarkdown('profile'),
      triggers: memory.renderObsidianMarkdown('triggers'),
      audit: memory.renderObsidianMarkdown('audit'),
    },
  });
});

app.post('/api/todos', (req, res) => {
  const result = memory.addTodo(String(req.body?.task || ''));
  res.json(result);
});

app.post('/api/todos/:id/complete', (req, res) => {
  const target = memory.getTodos('pending').find((t) => t.id === req.params.id);
  if (!target) return res.status(404).json({ ok: false, message: 'Todo not found' });
  return res.json(memory.completeTodo(target.task));
});

app.delete('/api/todos/:id', (req, res) => {
  res.json(memory.removeTodo(req.params.id));
});

app.post('/api/reminders', (req, res) => {
  const result = memory.addReminder(String(req.body?.text || ''), req.body?.dueTime ? String(req.body.dueTime) : null);
  res.json(result);
});

app.post('/api/reminders/:id/dismiss', (req, res) => {
  res.json(memory.dismissReminder(req.params.id));
});

app.post('/api/notes', (req, res) => {
  const title = String(req.body?.title || 'Quick Note');
  const content = String(req.body?.content || '');
  res.json(memory.saveNote(title, content));
});

// ─── System Janitor & Guardian Endpoints ────────────────────────────────────
app.get('/api/janitor/sessions', (_req, res) => {
  res.json({ sessions: janitor.getJanitorSessions() });
});

app.post('/api/janitor/run', async (req, res) => {
  try {
    const goal = String(req.body?.goal || 'Safe PC and disk cache maintenance');
    const dryRun = req.body?.dryRun !== false;
    const plan = await janitor.generateJanitorPlan(goal);
    const validations = plan.actions.map((a) => ({
      action: a,
      guardian: janitor.validateAction(a),
    }));
    const session = await janitor.executeJanitorPlanLive(plan, dryRun);
    res.json({ ok: true, plan, validations, session });
  } catch (err) {
    res.status(500).json({ error: err instanceof Error ? err.message : String(err) });
  }
});

// ─── Telegram Daemon Health & Control ───────────────────────────────────────
app.get('/api/telegram/status', async (_req, res) => {
  const status = await telegramDaemon.verifyTelegramBot();
  res.json(status);
});

app.post('/api/telegram/restart', async (_req, res) => {
  telegramDaemon.stopTelegramDaemon();
  const status = await telegramDaemon.startTelegramDaemon();
  res.json(status);
});

// ─── Windows PC Bridge (Desktop + Local Ollama 7B Relay) ────────────────────
function requireBridgeAuth(req: express.Request, res: express.Response, next: express.NextFunction) {
  const token = req.header('x-bridge-token') || '';
  if (!pcBridge.verifyBridgeToken(token)) {
    return res.status(401).json({ error: 'Unauthorized bridge token.' });
  }
  return next();
}

app.get('/api/bridge/status', (_req, res) => {
  res.json(pcBridge.getBridgeStatus());
});

app.get('/api/bridge/download', (req, res) => {
  const proto = req.header('x-forwarded-proto') || req.protocol || 'https';
  const host = req.header('x-forwarded-host') || req.get('host') || `localhost:${PORT}`;
  const origin = `${proto}://${host}`;
  const script = pcBridge.generateBridgeScript(origin, pcBridge.getBridgeToken());
  res.setHeader('Content-Type', 'application/javascript; charset=utf-8');
  res.setHeader('Content-Disposition', 'attachment; filename="pc-bridge.mjs"');
  res.send(script);
});

app.post('/api/bridge/heartbeat', requireBridgeAuth, (req, res) => {
  const status = pcBridge.recordHeartbeat({
    hostname: req.body?.hostname,
    platform: req.body?.platform,
    username: req.body?.username,
    ollamaAvailable: req.body?.ollamaAvailable,
    ollamaModels: req.body?.ollamaModels,
  });
  res.json({ ok: true, status });
});

app.get('/api/bridge/poll', requireBridgeAuth, async (_req, res) => {
  const job = await pcBridge.waitForNextJob(15_000);
  res.json({ ok: true, job });
});

app.post('/api/bridge/result', requireBridgeAuth, (req, res) => {
  const jobId = String(req.body?.jobId || '');
  const result = req.body?.result || { ok: false, error: 'Missing result payload' };
  const accepted = pcBridge.completeJob(jobId, result);
  res.json({ ok: accepted });
});

// ─── Google Workspace (Gmail & Google Calendar) ─────────────────────────────
app.get('/api/firebase-config', async (_req, res) => {
  try {
    const raw = await fs.readFile(path.join(__dirname, 'firebase-applet-config.json'), 'utf8');
    res.type('application/json').send(raw);
  } catch {
    res.status(404).json({ error: 'Firebase client config not found.' });
  }
});

app.get('/api/workspace/status', (_req, res) => {
  res.json(workspace.getWorkspaceStatus());
});

app.post('/api/workspace/session', (req, res) => {
  const token = workspace.getActiveWorkspaceToken(req.header('authorization'));
  if (!token) {
    return res.status(401).json({ error: 'Missing Authorization Bearer token.' });
  }
  workspace.setActiveWorkspaceSession(
    token,
    req.body?.email ? String(req.body.email) : null,
    req.body?.displayName ? String(req.body.displayName) : null
  );
  return res.json({ ok: true, workspace: workspace.getWorkspaceStatus() });
});

app.delete('/api/workspace/session', (_req, res) => {
  workspace.clearActiveWorkspaceSession();
  res.json({ ok: true, workspace: workspace.getWorkspaceStatus() });
});

app.post('/api/workspace/gmail/send', async (req, res) => {
  const token = workspace.getActiveWorkspaceToken(req.header('authorization'));
  if (!token) return res.status(401).json({ error: 'Sign in with Google required.' });
  const result = await workspace.sendGmailMessage(token, {
    to: String(req.body?.to || ''),
    subject: String(req.body?.subject || 'Message from Aria'),
    body: String(req.body?.body || ''),
  });
  memory.logAudit('web-user', 'send_gmail', 'HIGH', `Gmail to ${req.body?.to || ''}`, result.ok ? 'SUCCESS' : 'ERROR', result.message);
  return res.status(result.status).json(result);
});

app.get('/api/workspace/calendar/events', async (req, res) => {
  const token = workspace.getActiveWorkspaceToken(req.header('authorization'));
  if (!token) return res.status(401).json({ error: 'Sign in with Google required.' });
  const result = await workspace.listUpcomingCalendarEvents(token, 12);
  return res.status(result.status).json(result);
});

app.post('/api/workspace/calendar/events', async (req, res) => {
  const token = workspace.getActiveWorkspaceToken(req.header('authorization'));
  if (!token) return res.status(401).json({ error: 'Sign in with Google required.' });

  const startIso = req.body?.startIso ? String(req.body.startIso) : workspace.parseNaturalEventWindow(req.body?.timeHint).startIso;
  const endIso = req.body?.endIso
    ? String(req.body.endIso)
    : new Date(new Date(startIso).getTime() + 30 * 60 * 1000).toISOString();

  const result = await workspace.createCalendarEvent(token, {
    summary: String(req.body?.summary || ''),
    description: req.body?.description ? String(req.body.description) : undefined,
    startIso,
    endIso,
  });
  memory.logAudit('web-user', 'add_calendar_event', 'HIGH', `Calendar: ${req.body?.summary || ''}`, result.ok ? 'SUCCESS' : 'ERROR', result.message);
  return res.status(result.status).json(result);
});

app.delete('/api/workspace/calendar/events/:id', async (req, res) => {
  const token = workspace.getActiveWorkspaceToken(req.header('authorization'));
  if (!token) return res.status(401).json({ error: 'Sign in with Google required.' });
  const result = await workspace.deleteCalendarEvent(token, req.params.id);
  memory.logAudit('web-user', 'delete_calendar_event', 'HIGH', `Delete event ${req.params.id}`, result.ok ? 'SUCCESS' : 'ERROR', result.message);
  return res.status(result.status).json(result);
});

// ─── Direct Desktop Action Endpoint (Uses Windows Host or PC Bridge) ────────
app.post('/api/desktop/:action', async (req, res) => {
  const task: AriaTask = {
    action: String(req.params.action || ''),
    command: req.body?.command ? String(req.body.command) : null,
    target_path: req.body?.target_path ? String(req.body.target_path) : null,
    folder_name: req.body?.folder_name ? String(req.body.folder_name) : null,
    file_name: req.body?.file_name ? String(req.body.file_name) : null,
    file_content: req.body?.file_content ? String(req.body.file_content) : null,
    summary: String(req.body?.summary || req.params.action),
    risk_level: 'LOW',
  };
  const result = await executeTool(task, 'api-client', req.header('authorization'));
  res.status(result.status).json(result);
});

// ─── SPA Fallback ───────────────────────────────────────────────────────────
app.use((_req, res) => {
  res.sendFile(path.join(__dirname, 'public', 'index.html'));
});

app.listen(PORT, HOST, () => {
  console.log(`Aria Web Console & Daemon listening on http://${HOST}:${PORT}`);
  if (process.env.TELEGRAM_BOT_TOKEN) {
    void telegramDaemon.startTelegramDaemon().then((s) => {
      console.log('[Telegram Daemon]', s.running ? `Online as @${s.botUsername}` : s.lastError);
    });
  } else {
    console.log('[Telegram Daemon] Standby — set TELEGRAM_BOT_TOKEN in environment to enable polling.');
  }
});
