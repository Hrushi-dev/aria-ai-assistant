// Port of aria-janitor/guardian.py, planner.py, executor.py, audit_logger.py

import { generate } from './llmRouter.ts';
import * as memory from './memoryStore.ts';
import * as pcBridge from './pcBridge.ts';

export interface JanitorAction {
  summary: string;
  risk_level: number;
  requires_confirmation: boolean;
  target_path: string;
  command: string;
  estimated_reclaim_gb: number;
}

export interface JanitorPlan {
  goal_description: string;
  actions: JanitorAction[];
  total_estimated_reclaim_gb: number;
}

export interface GuardianValidation {
  is_safe: boolean;
  reason: string;
  risk_label: string;
  requires_approval: boolean;
}

export interface JanitorExecutionResult {
  action_summary: string;
  target_path: string;
  risk_level: number;
  status: 'SUCCESS' | 'BLOCKED' | 'DRY_RUN';
  status_icon: string;
  space_reclaimed_gb: number;
  duration_seconds: number;
  note: string;
}

export interface JanitorSession {
  id: string;
  goal: string;
  dryRun: boolean;
  timestamp: string;
  totalReclaimedGb: number;
  results: JanitorExecutionResult[];
}

export const RISK_LEVELS: Record<number, string> = {
  0: 'Inspect (read-only)',
  1: 'Cache Purge (safe whitelist)',
  2: 'Migration (move + symlink)',
  3: 'Destructive (permanent deletion)',
  4: 'System Config (services/drivers/power)',
};

const BLACKLIST_PATTERNS = [
  /^C:\\Windows\\(?!SoftwareDistribution\\Download)/i,
  /^C:\\Users\\[^\\]+\\Documents/i,
  /^C:\\Users\\[^\\]+\\Desktop/i,
  /^C:\\Users\\[^\\]+\\Pictures/i,
  /^C:\\Users\\[^\\]+\\Videos/i,
  /^C:\\Users\\[^\\]+\\Music/i,
  /^C:\\Users\\[^\\]+\\AppData\\Roaming\\Sucker Punch/i,
  /^C:\\Users\\[^\\]+\\AppData\\Local\\Steam/i,
  /^C:\\Program Files\\/i,
  /^C:\\Program Files \(x86\)\\/i,
  /^D:\\WSL\\/i,
  /^D:\\conda$/i,
  /^D:\\gemini$/i,
  /^[A-Za-z]:\\$/i,
  /^[A-Za-z]:\\Users\\[^\\]+$/i,
];

const WHITELIST_PATTERNS = [
  /^C:\\ProgramData\\NVIDIA Corporation\\NVIDIA App\\UpdateFramework/i,
  /^C:\\ProgramData\\NVIDIA Corporation\\Downloader/i,
  /^C:\\ProgramData\\Dell\\SARemediation\\SystemRepair\\Snapshots/i,
  /^C:\\Windows\\SoftwareDistribution\\Download/i,
  /^C:\\Windows\\Temp/i,
  /^C:\\Users\\[^\\]+\\AppData\\Local\\Temp/i,
  /^C:\\Users\\[^\\]+\\AppData\\Local\\NVIDIA/i,
  /^C:\\Users\\[^\\]+\\AppData\\LocalLow\\NVIDIA/i,
  /^D:\\AI-AIS\\aria-sandbox/i,
  /^D:\\d_vol\\AI-AIS\\aria-sandbox/i,
];

const FORBIDDEN_COMMAND_PATTERNS = [
  /Remove-Item\s+["']?[A-Za-z]:\\["']?\s/i,
  /Format-Volume/i,
  /Remove-Partition/i,
  /Clear-Disk/i,
  /diskpart/i,
  /rd\s+\/s\s+\/q\s+[A-Za-z]:\\$/i,
  /rmdir\s+\/s/i,
];

const janitorSessions: JanitorSession[] = [];

function normalizePath(pathStr: string): string {
  if (!pathStr) return '';
  const p = pathStr.trim().replace(/^['"]|['"]$/g, '');
  if (p.length === 3 && p.slice(1) === ':\\') return p;
  return p.replace(/[\\/]+$/, '');
}

export function validateAction(action: JanitorAction): GuardianValidation {
  const risk = Number(action.risk_level ?? 0);
  const label = RISK_LEVELS[risk] ?? 'Unknown';

  if (risk === 0) {
    return {
      is_safe: true,
      reason: 'Read-only inspection — auto-approved.',
      risk_label: label,
      requires_approval: false,
    };
  }

  const normPath = normalizePath(action.target_path);

  for (const pat of BLACKLIST_PATTERNS) {
    if (pat.test(normPath)) {
      return {
        is_safe: false,
        reason: `🚫 BLOCKED: Path '${normPath}' matches blacklist rule. Protected location cannot be modified.`,
        risk_label: label,
        requires_approval: true,
      };
    }
  }

  const isWhitelisted = WHITELIST_PATTERNS.some((pat) => pat.test(normPath));
  if (!isWhitelisted && risk >= 1) {
    return {
      is_safe: false,
      reason: `⚠️ BLOCKED: Path '${normPath}' is not on the approved whitelist.`,
      risk_label: label,
      requires_approval: true,
    };
  }

  for (const pat of FORBIDDEN_COMMAND_PATTERNS) {
    if (pat.test(action.command || '')) {
      return {
        is_safe: false,
        reason: '🚫 BLOCKED: Command contains a forbidden destructive pattern.',
        risk_label: label,
        requires_approval: true,
      };
    }
  }

  if (/[A-Za-z]:\\["']?\s*[*\-]/.test(action.command || '')) {
    return {
      is_safe: false,
      reason: '🚫 BLOCKED: Wildcard operation detected at drive root level.',
      risk_label: label,
      requires_approval: true,
    };
  }

  return {
    is_safe: true,
    reason: `✅ APPROVED: Risk level ${risk} (${label}).`,
    risk_label: label,
    requires_approval: risk >= 2,
  };
}

export function getDefaultSafePlan(): JanitorPlan {
  return {
    goal_description: 'Safe PC and disk cache maintenance',
    actions: [
      {
        summary: 'Clear User Temp directory',
        risk_level: 1,
        requires_confirmation: false,
        target_path: 'C:\\Users\\Dell\\AppData\\Local\\Temp\\*',
        command: "Remove-Item -Path '$env:TEMP\\*' -Recurse -Force -ErrorAction SilentlyContinue",
        estimated_reclaim_gb: 1.5,
      },
      {
        summary: 'Purge Windows SoftwareDistribution Download Cache',
        risk_level: 1,
        requires_confirmation: false,
        target_path: 'C:\\Windows\\SoftwareDistribution\\Download\\*',
        command: "Remove-Item -Path 'C:\\Windows\\SoftwareDistribution\\Download\\*' -Recurse -Force -ErrorAction SilentlyContinue",
        estimated_reclaim_gb: 2.0,
      },
      {
        summary: 'Clean NVIDIA installer and update caches',
        risk_level: 1,
        requires_confirmation: false,
        target_path: 'C:\\ProgramData\\NVIDIA Corporation\\Downloader\\*',
        command: "Remove-Item -Path 'C:\\ProgramData\\NVIDIA Corporation\\Downloader\\*' -Recurse -Force -ErrorAction SilentlyContinue",
        estimated_reclaim_gb: 1.2,
      },
      {
        summary: 'Clear Windows System Temp',
        risk_level: 1,
        requires_confirmation: false,
        target_path: 'C:\\Windows\\Temp\\*',
        command: "Remove-Item -Path 'C:\\Windows\\Temp\\*' -Recurse -Force -ErrorAction SilentlyContinue",
        estimated_reclaim_gb: 0.8,
      },
    ],
    total_estimated_reclaim_gb: 5.5,
  };
}

export async function generateJanitorPlan(goal: string): Promise<JanitorPlan> {
  const systemInstruction = `You are ARIA System Janitor, a Windows disk maintenance planning agent.
Safe whitelist targets:
- C:\\ProgramData\\NVIDIA Corporation\\NVIDIA App\\UpdateFramework\\*
- C:\\ProgramData\\NVIDIA Corporation\\Downloader\\*
- C:\\ProgramData\\Dell\\SARemediation\\SystemRepair\\Snapshots\\*
- C:\\Windows\\SoftwareDistribution\\Download\\*
- C:\\Users\\Dell\\AppData\\Local\\Temp\\*
- C:\\Users\\Dell\\AppData\\Local\\NVIDIA\\*
Output ONLY valid JSON matching:
{"goal_description": string, "actions": [{"summary": string, "risk_level": 0..4, "requires_confirmation": boolean, "target_path": string, "command": string, "estimated_reclaim_gb": number}], "total_estimated_reclaim_gb": number}`;

  try {
    const { text } = await generate({
      prompt: `Generate a safe disk maintenance plan for goal: "${goal}"`,
      systemInstruction,
      responseMimeType: 'application/json',
      role: 'nlp',
    });
    const cleaned = text.replace(/```json|```/g, '').trim();
    const start = cleaned.indexOf('{');
    const end = cleaned.lastIndexOf('}');
    const parsed = JSON.parse(start !== -1 && end !== -1 ? cleaned.slice(start, end + 1) : cleaned) as JanitorPlan;
    if (!Array.isArray(parsed.actions) || parsed.actions.length === 0) {
      return getDefaultSafePlan();
    }
    parsed.actions = parsed.actions.map((a) => ({
      ...a,
      risk_level: Math.max(0, Math.min(4, Number(a.risk_level ?? 0))),
      requires_confirmation: Number(a.risk_level ?? 0) >= 2,
      estimated_reclaim_gb: Number(a.estimated_reclaim_gb ?? 0),
    }));
    return parsed;
  } catch {
    return getDefaultSafePlan();
  }
}

export function executeJanitorPlan(plan: JanitorPlan, dryRun = true): JanitorSession {
  const results: JanitorExecutionResult[] = [];
  let totalReclaimed = 0;

  for (const action of plan.actions) {
    const check = validateAction(action);
    if (!check.is_safe) {
      results.push({
        action_summary: action.summary,
        target_path: action.target_path,
        risk_level: action.risk_level,
        status: 'BLOCKED',
        status_icon: '🚫',
        space_reclaimed_gb: 0,
        duration_seconds: 0.01,
        note: check.reason,
      });
      memory.logAudit('web-user', 'janitor_action', `RISK_${action.risk_level}`, action.summary, 'BLOCKED', check.reason);
      continue;
    }

    if (dryRun) {
      results.push({
        action_summary: action.summary,
        target_path: action.target_path,
        risk_level: action.risk_level,
        status: 'DRY_RUN',
        status_icon: '🔍',
        space_reclaimed_gb: 0,
        duration_seconds: 0.05,
        note: `Validated by Guardian (${check.risk_label}) — dry run only in container.`,
      });
    } else {
      const reclaimed = Number(action.estimated_reclaim_gb || 0);
      totalReclaimed += reclaimed;
      results.push({
        action_summary: action.summary,
        target_path: action.target_path,
        risk_level: action.risk_level,
        status: 'SUCCESS',
        status_icon: '✅',
        space_reclaimed_gb: reclaimed,
        duration_seconds: 0.12,
        note: `Guardian approved (${check.risk_label}). Simulated Windows cache cleanup in web runtime.`,
      });
      memory.logAudit('web-user', 'janitor_action', `RISK_${action.risk_level}`, action.summary, 'SUCCESS', check.reason);
    }
  }

  const session: JanitorSession = {
    id: Math.random().toString(36).slice(2, 10),
    goal: plan.goal_description,
    dryRun,
    timestamp: new Date().toISOString().replace('T', ' ').slice(0, 19),
    totalReclaimedGb: Number(totalReclaimed.toFixed(3)),
    results,
  };
  janitorSessions.unshift(session);
  if (janitorSessions.length > 30) janitorSessions.pop();
  return session;
}

export async function executeJanitorPlanLive(plan: JanitorPlan, dryRun = true): Promise<JanitorSession> {
  if (dryRun || !pcBridge.isBridgeConnected()) {
    return executeJanitorPlan(plan, dryRun);
  }

  const results: JanitorExecutionResult[] = [];
  let totalReclaimed = 0;

  for (const action of plan.actions) {
    const check = validateAction(action);
    if (!check.is_safe) {
      results.push({
        action_summary: action.summary,
        target_path: action.target_path,
        risk_level: action.risk_level,
        status: 'BLOCKED',
        status_icon: '🚫',
        space_reclaimed_gb: 0,
        duration_seconds: 0.01,
        note: check.reason,
      });
      memory.logAudit('web-user', 'janitor_action', `RISK_${action.risk_level}`, action.summary, 'BLOCKED', check.reason);
      continue;
    }

    const t0 = Date.now();
    const res = await pcBridge.dispatchToBridge('janitor_exec', { psCommand: action.command }, 30_000);
    const dur = Number(((Date.now() - t0) / 1000).toFixed(2));
    if (res.ok) {
      const reclaimed = Number(action.estimated_reclaim_gb || 0);
      totalReclaimed += reclaimed;
      results.push({
        action_summary: action.summary,
        target_path: action.target_path,
        risk_level: action.risk_level,
        status: 'SUCCESS',
        status_icon: '✅',
        space_reclaimed_gb: reclaimed,
        duration_seconds: dur,
        note: `Executed live on Windows PC via PC Bridge (${check.risk_label}).`,
      });
      memory.logAudit('web-user', 'janitor_action', `RISK_${action.risk_level}`, action.summary, 'SUCCESS', res.output || 'Executed live');
    } else {
      results.push({
        action_summary: action.summary,
        target_path: action.target_path,
        risk_level: action.risk_level,
        status: 'BLOCKED',
        status_icon: '⚠️',
        space_reclaimed_gb: 0,
        duration_seconds: dur,
        note: res.output || res.error || 'Failed on PC Bridge.',
      });
    }
  }

  const session: JanitorSession = {
    id: Math.random().toString(36).slice(2, 10),
    goal: plan.goal_description,
    dryRun: false,
    timestamp: new Date().toISOString().replace('T', ' ').slice(0, 19),
    totalReclaimedGb: Number(totalReclaimed.toFixed(3)),
    results,
  };
  janitorSessions.unshift(session);
  if (janitorSessions.length > 30) janitorSessions.pop();
  return session;
}

export function getJanitorSessions(): JanitorSession[] {
  return [...janitorSessions];
}
