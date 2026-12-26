// Port of aria-core/planner.py & aria-core/permission_gateway.py

import { generate } from './llmRouter.ts';

export interface PlanStep {
  step_id: number;
  tool: string;
  description: string;
  params: Record<string, unknown>;
}

export interface ExecutionPlan {
  goal_id: string;
  goal_description: string;
  steps: PlanStep[];
  scope_boundary: {
    allowed_read_paths: string[];
    allowed_write_paths: string[];
    external_actions: string[];
  };
}

export async function generatePlan(goal: string): Promise<ExecutionPlan> {
  const prompt = `Generate a strict JSON execution plan for this goal: '${goal}'
Schema:
{
  "goal_id": "plan_1234",
  "goal_description": "short description",
  "steps": [{"step_id": 1, "tool": "add_todo", "description": "what this does", "params": {"command": "..."}}],
  "scope_boundary": {"allowed_read_paths": ["vault"], "allowed_write_paths": ["vault"], "external_actions": []}
}
Valid tools: add_todo, list_todos, add_reminder, save_note, search_obsidian, janitor_clean, web_search, list_projects.
Return ONLY valid JSON.`;

  try {
    const { text } = await generate({
      prompt,
      responseMimeType: 'application/json',
      role: 'code',
    });
    const cleaned = text.replace(/```json|```/g, '').trim();
    const start = cleaned.indexOf('{');
    const end = cleaned.lastIndexOf('}');
    const parsed = JSON.parse(start !== -1 && end !== -1 ? cleaned.slice(start, end + 1) : cleaned) as ExecutionPlan;
    if (!parsed.goal_id) parsed.goal_id = `plan_${Math.random().toString(36).slice(2, 10)}`;
    if (!Array.isArray(parsed.steps) || parsed.steps.length === 0) {
      throw new Error('Empty plan');
    }
    return parsed;
  } catch {
    return {
      goal_id: `plan_${Math.random().toString(36).slice(2, 10)}`,
      goal_description: goal,
      steps: [
        {
          step_id: 1,
          tool: 'save_note',
          description: `Capture goal '${goal}' in Obsidian notes`,
          params: { file_name: 'Goal Plan', file_content: goal },
        },
        {
          step_id: 2,
          tool: 'add_todo',
          description: `Track '${goal}' in Todo list`,
          params: { command: goal },
        },
      ],
      scope_boundary: {
        allowed_read_paths: ['Obsidian Vault'],
        allowed_write_paths: ['Obsidian Vault'],
        external_actions: [],
      },
    };
  }
}

export function formatScopeCard(plan: ExecutionPlan): string {
  const steps = plan.steps.map((s, i) => `${i + 1}. [${s.tool}] ${s.description}`).join('\n');
  return [
    '📋 Scope Contract Proposed',
    `Goal: ${plan.goal_description}`,
    '',
    'Execution Steps:',
    steps,
    '',
    `Read: ${plan.scope_boundary.allowed_read_paths.join(', ') || 'None'}`,
    `Write: ${plan.scope_boundary.allowed_write_paths.join(', ') || 'None'}`,
    `External: ${plan.scope_boundary.external_actions.join(', ') || 'None'}`,
  ].join('\n');
}
