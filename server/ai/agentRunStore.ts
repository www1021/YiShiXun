import Database from "better-sqlite3";
import { mkdirSync } from "node:fs";
import { randomUUID } from "node:crypto";
import path from "node:path";
import type { AgentTraceStep } from "./toolLoop.js";

export type AgentRunRecord = {
  id?: string;
  task: string;
  provider?: string;
  model?: string;
  ok: boolean;
  stoppedBy: string;
  steps: AgentTraceStep[];
  toolCallCount: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  latencyMs: number;
  error?: string;
  createdAt?: string;
};

export type StoredAgentRun = {
  id: string;
  task: string;
  provider: string | null;
  model: string | null;
  ok: boolean;
  stoppedBy: string;
  stepCount: number;
  toolCallCount: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  latencyMs: number;
  error: string | null;
  trace: AgentTraceStep[];
  createdAt: string;
};

let cached: { dbPath: string; db: Database.Database } | undefined;

function getDbPath() {
  return process.env.AGENT_RUNS_DB_PATH || path.resolve("data", "agent-runs.db");
}

function getDb() {
  const dbPath = getDbPath();

  if (cached?.dbPath === dbPath) {
    return cached.db;
  }

  if (cached) {
    try {
      cached.db.close();
    } catch {
      // ignore close errors when switching db path
    }
    cached = undefined;
  }

  mkdirSync(path.dirname(dbPath), { recursive: true });
  const db = new Database(dbPath);
  db.pragma("journal_mode = WAL");
  db.exec(`
    CREATE TABLE IF NOT EXISTS agent_runs (
      id TEXT PRIMARY KEY,
      task TEXT NOT NULL,
      provider TEXT,
      model TEXT,
      ok INTEGER NOT NULL,
      stopped_by TEXT NOT NULL,
      step_count INTEGER NOT NULL,
      tool_call_count INTEGER NOT NULL,
      prompt_tokens INTEGER NOT NULL,
      completion_tokens INTEGER NOT NULL,
      total_tokens INTEGER NOT NULL,
      latency_ms INTEGER NOT NULL,
      error TEXT,
      trace_json TEXT NOT NULL,
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_agent_runs_created_at ON agent_runs(created_at);
    CREATE INDEX IF NOT EXISTS idx_agent_runs_task ON agent_runs(task);
  `);
  cached = { dbPath, db };
  return db;
}

export function recordAgentRun(record: AgentRunRecord): string {
  const id = record.id || `run_${randomUUID()}`;
  const createdAt = record.createdAt || new Date().toISOString();
  const db = getDb();
  db.prepare(
    `
    INSERT INTO agent_runs
      (id, task, provider, model, ok, stopped_by, step_count, tool_call_count,
       prompt_tokens, completion_tokens, total_tokens, latency_ms, error, trace_json, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `
  ).run(
    id,
    record.task,
    record.provider ?? null,
    record.model ?? null,
    record.ok ? 1 : 0,
    record.stoppedBy,
    record.steps.length,
    Math.max(0, Math.round(record.toolCallCount)),
    Math.max(0, Math.round(record.promptTokens)),
    Math.max(0, Math.round(record.completionTokens)),
    Math.max(0, Math.round(record.totalTokens)),
    Math.max(0, Math.round(record.latencyMs)),
    record.error ?? null,
    JSON.stringify(record.steps),
    createdAt
  );
  return id;
}

type AgentRunRow = {
  id: string;
  task: string;
  provider: string | null;
  model: string | null;
  ok: number;
  stopped_by: string;
  step_count: number;
  tool_call_count: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  latency_ms: number;
  error: string | null;
  trace_json: string;
  created_at: string;
};

export function listAgentRuns(options: { limit?: number; task?: string } = {}): StoredAgentRun[] {
  const db = getDb();
  const limit = Math.max(1, Math.min(100, Math.floor(options.limit ?? 20)));
  const rows = options.task
    ? (db
        .prepare(
          `SELECT * FROM agent_runs WHERE task = ? ORDER BY created_at DESC, rowid DESC LIMIT ?`
        )
        .all(options.task, limit) as AgentRunRow[])
    : (db
        .prepare(`SELECT * FROM agent_runs ORDER BY created_at DESC, rowid DESC LIMIT ?`)
        .all(limit) as AgentRunRow[]);

  return rows.map((row) => ({
    id: row.id,
    task: row.task,
    provider: row.provider,
    model: row.model,
    ok: row.ok === 1,
    stoppedBy: row.stopped_by,
    stepCount: row.step_count,
    toolCallCount: row.tool_call_count,
    promptTokens: row.prompt_tokens,
    completionTokens: row.completion_tokens,
    totalTokens: row.total_tokens,
    latencyMs: row.latency_ms,
    error: row.error,
    trace: safeParseTrace(row.trace_json),
    createdAt: row.created_at
  }));
}

function safeParseTrace(value: string): AgentTraceStep[] {
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? (parsed as AgentTraceStep[]) : [];
  } catch {
    return [];
  }
}

export function closeAgentRunStoreForTests() {
  if (cached) {
    try {
      cached.db.close();
    } catch {
      // ignore
    }
    cached = undefined;
  }
}
