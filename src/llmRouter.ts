// Port of aria-core/llm_clients.py & aria-core/router.py
// Server-side LLM routing using @google/genai, OpenRouter, Groq, and Ollama

import { GoogleGenAI } from '@google/genai';
import * as memory from './memoryStore.ts';
import * as pcBridge from './pcBridge.ts';

export class RouterError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'RouterError';
  }
}

export interface ChatHistoryEntry {
  role: 'user' | 'assistant';
  content: string;
}

export interface GenerateOptions {
  prompt: string;
  systemInstruction?: string;
  history?: ChatHistoryEntry[];
  engineOverride?: string;
  role?: 'quick' | 'nlp' | 'code';
  responseMimeType?: string;
}

function getGeminiKeys(engine: string): string[] {
  const candidates =
    engine === 'API2'
      ? [process.env.GEMINI_API_KEY_2, process.env.GEMINI_API_KEY_1, process.env.GEMINI_API_KEY]
      : [process.env.GEMINI_API_KEY_1, process.env.GEMINI_API_KEY, process.env.GEMINI_API_KEY_2];
  return Array.from(
    new Set(
      candidates
        .map((k) => (k || '').trim())
        .filter((k) => k.length > 10 && !k.toLowerCase().startsWith('your_'))
    )
  );
}

export function getConfiguredProviders() {
  const isReal = (v?: string) => {
    const s = (v || '').trim();
    return s.length > 8 && !s.toLowerCase().startsWith('your_');
  };
  return {
    gemini: isReal(process.env.GEMINI_API_KEY) || isReal(process.env.GEMINI_API_KEY_1) || isReal(process.env.GEMINI_API_KEY_2),
    geminiKey1: isReal(process.env.GEMINI_API_KEY_1) || isReal(process.env.GEMINI_API_KEY),
    geminiKey2: isReal(process.env.GEMINI_API_KEY_2),
    openrouter: isReal(process.env.OPENROUTER_API_KEY),
    groq: isReal(process.env.GROQ_API_KEY),
    telegramBot: isReal(process.env.TELEGRAM_BOT_TOKEN),
  };
}

async function callGemini(
  apiKeys: string[],
  model: string,
  options: GenerateOptions
): Promise<string> {
  const historyPrefix = options.history?.length
    ? options.history.map((m) => `${m.role === 'user' ? 'User' : 'Aria'}: ${m.content}`).join('\n') + '\n'
    : '';

  const modelsToTry = Array.from(new Set([model, 'gemini-4-hydrogen', 'gemini-3.5-flash-lite']));
  let lastErr: unknown = null;

  for (const apiKey of apiKeys) {
    const ai = new GoogleGenAI({ apiKey });
    for (const candidate of modelsToTry) {
      try {
        const resp = await ai.models.generateContent({
          model: candidate,
          contents: `${historyPrefix}${options.prompt}`,
          config: {
            ...(options.systemInstruction ? { systemInstruction: options.systemInstruction } : {}),
            ...(options.responseMimeType ? { responseMimeType: options.responseMimeType } : {}),
            temperature: 0.1,
            maxOutputTokens: 1400,
          },
        });
        if (resp.text) {
          if (candidate !== model) {
            memory.setFact('active_llm_model', candidate);
          }
          return resp.text;
        }
      } catch (err) {
        lastErr = err;
        const msg = err instanceof Error ? err.message : String(err);
        if (msg.includes('API_KEY_INVALID') || msg.includes('401') || msg.includes('403')) {
          break; // Try next API key
        }
        if (msg.includes('404') || msg.includes('NOT_FOUND') || msg.includes('no longer available')) {
          continue; // Try next model
        }
        break; // Try next key on quota/other errors
      }
    }
  }

  throw lastErr instanceof Error ? lastErr : new RouterError('Empty response from Gemini');
}

async function callOpenAICompatible(
  url: string,
  apiKey: string,
  model: string,
  options: GenerateOptions
): Promise<string> {
  const messages: Array<{ role: string; content: string }> = [];
  if (options.systemInstruction) {
    messages.push({ role: 'system', content: options.systemInstruction });
  }
  for (const h of options.history ?? []) {
    messages.push({ role: h.role, content: h.content });
  }
  messages.push({ role: 'user', content: options.prompt });

  const resp = await fetch(url, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${apiKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ model, messages }),
    signal: AbortSignal.timeout(30000),
  });

  if (!resp.ok) {
    const errText = await resp.text();
    if (resp.status === 429) {
      throw new RouterError(`Quota/rate limit hit (${resp.status}): ${errText.slice(0, 200)}`);
    }
    throw new RouterError(`HTTP ${resp.status}: ${errText.slice(0, 200)}`);
  }

  const data = (await resp.json()) as {
    choices?: Array<{ message?: { content?: string } }>;
  };
  const text = data.choices?.[0]?.message?.content;
  if (!text) {
    throw new RouterError('Invalid response format from OpenAI-compatible provider');
  }
  return text;
}

async function callOllama(model: string, options: GenerateOptions): Promise<string> {
  const baseUrl = (process.env.OLLAMA_BASE_URL || 'http://localhost:11434').replace(/\/+$/, '');
  const messages: Array<{ role: string; content: string }> = [];
  if (options.systemInstruction) {
    messages.push({ role: 'system', content: options.systemInstruction });
  }
  for (const h of (options.history ?? []).slice(-4)) {
    messages.push({ role: h.role, content: h.content });
  }
  messages.push({
    role: 'user',
    content: options.prompt.length > 8000 ? `${options.prompt.slice(0, 7997)}...` : options.prompt,
  });

  const resp = await fetch(`${baseUrl}/api/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      model,
      messages,
      stream: false,
      options: { num_ctx: 4096, temperature: 0.0 },
    }),
    signal: AbortSignal.timeout(8000),
  });

  if (!resp.ok) {
    throw new RouterError(`Ollama returned ${resp.status}`);
  }
  const data = (await resp.json()) as { message?: { content?: string } };
  if (!data.message?.content) {
    throw new RouterError('Invalid response format from Ollama');
  }
  return data.message.content;
}

export async function generate(
  options: GenerateOptions
): Promise<{ text: string; engine: string; fallbackFrom?: string }> {
  const rawMode = (options.engineOverride || memory.getFact('active_model_mode') || 'API1').toUpperCase();
  let engine = 'API1';
  if (rawMode === 'CLOUD' || rawMode === 'API1') engine = 'API1';
  else if (rawMode === 'API2') engine = 'API2';
  else if (rawMode === 'OPENROUTER') engine = 'OPENROUTER';
  else if (rawMode === 'GROQ') engine = 'GROQ';
  else if (rawMode === 'LOCAL') engine = 'LOCAL';

  const start = Date.now();
  try {
    let text = '';
    let fallbackFrom: string | undefined;

    if (engine === 'API1' || engine === 'API2') {
      const keys = getGeminiKeys(engine);
      if (!keys.length) {
        throw new RouterError(`Engine ${engine} is missing GEMINI_API_KEY configuration.`);
      }
      const activeModel = memory.getFact('active_llm_model') || 'gemini-4-hydrogen';
      text = await callGemini(keys, activeModel, options);
    } else if (engine === 'OPENROUTER') {
      const key = process.env.OPENROUTER_API_KEY;
      if (!key) throw new RouterError('Engine OPENROUTER is missing OPENROUTER_API_KEY.');
      const model = process.env.OPENROUTER_DEFAULT_MODEL || 'cohere/north-mini-code:free';
      text = await callOpenAICompatible('https://openrouter.ai/api/v1/chat/completions', key, model, options);
    } else if (engine === 'GROQ') {
      const key = process.env.GROQ_API_KEY;
      if (!key) throw new RouterError('Engine GROQ is missing GROQ_API_KEY.');
      text = await callOpenAICompatible(
        'https://api.groq.com/openai/v1/chat/completions',
        key,
        'llama-3.3-70b-versatile',
        options
      );
    } else if (engine === 'LOCAL') {
      const configuredLocal = (process.env.OLLAMA_MODEL || '').trim();
      const modelMap = {
        quick: configuredLocal || 'qwen2.5:7b',
        nlp: configuredLocal || 'qwen2.5:7b',
        code: configuredLocal || 'qwen2.5:7b',
      };
      const targetModel = modelMap[options.role ?? 'nlp'];

      // 1. Prefer live Windows PC Bridge relay to the user's real local Ollama 7B model
      if (pcBridge.isBridgeConnected()) {
        const messages: Array<{ role: string; content: string }> = [];
        if (options.systemInstruction) {
          messages.push({ role: 'system', content: options.systemInstruction });
        }
        for (const h of (options.history ?? []).slice(-4)) {
          messages.push({ role: h.role, content: h.content });
        }
        messages.push({
          role: 'user',
          content: options.prompt.length > 8000 ? `${options.prompt.slice(0, 7997)}...` : options.prompt,
        });

        const bridged = await pcBridge.dispatchToBridge(
          'ollama_chat',
          { model: targetModel, messages },
          45_000
        );
        if (bridged.ok && bridged.text) {
          text = bridged.text;
          if (bridged.output) {
            memory.setFact('active_llm_model', bridged.output);
          }
        }
      }

      // 2. Otherwise try direct Ollama URL (when running locally on Windows or via tunnel)
      if (!text) {
        try {
          text = await callOllama(targetModel, options);
        } catch (localErr) {
          // 3. Fall back to Gemini Cloud so the user still gets a reply instead of silence
          const keys = getGeminiKeys('API1');
          if (keys.length > 0) {
            text = await callGemini(keys, 'gemini-4-hydrogen', options);
            fallbackFrom = 'LOCAL';
            engine = 'API1';
          } else {
            throw localErr;
          }
        }
      }
    }

    const latencyMs = Date.now() - start;
    memory.updateEngineMetric(engine, Math.ceil(text.length / 4), 200, latencyMs, 0, 0);
    return { text, engine, fallbackFrom };
  } catch (err) {
    const latencyMs = Date.now() - start;
    memory.updateEngineMetric(engine, 0, 500, latencyMs, 1, Date.now());
    throw err;
  }
}
