import Database from "better-sqlite3";
import { mkdirSync } from "node:fs";
import path from "node:path";

export type LlmCallRecord = {
  task: string;
  provider: string;
  model: string;
  ok: boolean;
  statusCode?: number;
  errorType?: string;
  latencyMs: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  estimated: boolean;
  httpAttempts: number;
  fallbackUsed: boolean;
  streamed: boolean;
  createdAt?: string;
};

export type LlmUsageSummary = {
  totals: {
    calls: number;
    succeeded: number;
    failed: number;
    promptTokens: number;
    completionTokens: number;
    totalTokens: number;
    estimatedCalls: number;
    fallbackCalls: number;
  };
  byProvider: Array<{
    provider: string;
    calls: number;
    failed: number;
    totalTokens: number;
    avgLatencyMs: number;
  }>;
  byTask: Array<{
    task: string;
    calls: number;
    failed: number;
    totalTokens: number;
    avgLatencyMs: number;
  }>;
  latencyMs: { p50: number; p95: number; max: number };
  recentErrors: Array<{
    createdAt: string;
    task: string;
    provider: string;
    model: string;
    statusCode: number | null;
    errorType: string | null;
    latencyMs: number;
  }>;
};

let cached: { dbPath: string; db: Database.Database } | undefined;

function getDbPath() {
  return process.env.LLM_USAGE_DB_PATH || path.resolve("data", "llm-usage.db");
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
    CREATE TABLE IF NOT EXISTS llm_calls (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      task TEXT NOT NULL,
      provider TEXT NOT NULL,
      model TEXT NOT NULL,
      ok INTEGER NOT NULL,
      status_code INTEGER,
      error_type TEXT,
      latency_ms INTEGER NOT NULL,
      prompt_tokens INTEGER NOT NULL,
      completion_tokens INTEGER NOT NULL,
      total_tokens INTEGER NOT NULL,
      estimated INTEGER NOT NULL,
      http_attempts INTEGER NOT NULL,
      fallback_used INTEGER NOT NULL,
      streamed INTEGER NOT NULL,
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_llm_calls_created_at ON llm_calls(created_at);
    CREATE INDEX IF NOT EXISTS idx_llm_calls_provider ON llm_calls(provider);
    CREATE INDEX IF NOT EXISTS idx_llm_calls_task ON llm_calls(task);
  `);
  cached = { dbPath, db };
  return db;
}

export function recordLlmCall(record: LlmCallRecord) {
  const db = getDb();
  db.prepare(
    `
    INSERT INTO llm_calls
      (task, provider, model, ok, status_code, error_type, latency_ms,
       prompt_tokens, completion_tokens, total_tokens, estimated,
       http_attempts, fallback_used, streamed, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `
  ).run(
    record.task,
    record.provider,
    record.model,
    record.ok ? 1 : 0,
    record.statusCode ?? null,
    record.errorType ?? null,
    Math.max(0, Math.round(record.latencyMs)),
    Math.max(0, Math.round(record.promptTokens)),
    Math.max(0, Math.round(record.completionTokens)),
    Math.max(0, Math.round(record.totalTokens)),
    record.estimated ? 1 : 0,
    Math.max(1, Math.round(record.httpAttempts)),
    record.fallbackUsed ? 1 : 0,
    record.streamed ? 1 : 0,
    record.createdAt || new Date().toISOString()
  );
}

type AggregateRow = {
  provider: string;
  task: string;
  calls: number;
  failed: number;
  total_tokens: number;
  avg_latency: number;
};

type ErrorRow = {
  created_at: string;
  task: string;
  provider: string;
  model: string;
  status_code: number | null;
  error_type: string | null;
  latency_ms: number;
};

export function getLlmUsageSummary(options: { since?: string; recentLimit?: number } = {}): LlmUsageSummary {
  const db = getDb();
  const since = options.since || "";
  const recentLimit = Math.max(1, Math.min(50, options.recentLimit ?? 10));
  const where = since ? "WHERE created_at >= ?" : "";
  const params = since ? [since] : [];

  const totalsRow = db
    .prepare(
      `
      SELECT
        COUNT(*) AS calls,
        SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS succeeded,
        SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS failed,
        COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
        COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
        COALESCE(SUM(total_tokens), 0) AS total_tokens,
        SUM(CASE WHEN estimated = 1 THEN 1 ELSE 0 END) AS estimated_calls,
        SUM(CASE WHEN fallback_used = 1 THEN 1 ELSE 0 END) AS fallback_calls
      FROM llm_calls ${where}
      `
    )
    .get(...params) as {
    calls: number;
    succeeded: number | null;
    failed: number | null;
    prompt_tokens: number;
    completion_tokens: number;
    total_tokens: number;
    estimated_calls: number | null;
    fallback_calls: number | null;
  };

  const byProvider = db
    .prepare(
      `
      SELECT provider, task, COUNT(*) AS calls,
        SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS failed,
        COALESCE(SUM(total_tokens), 0) AS total_tokens,
        COALESCE(AVG(latency_ms), 0) AS avg_latency
      FROM llm_calls ${where}
      GROUP BY provider, task
      ORDER BY calls DESC
      `
    )
    .all(...params) as AggregateRow[];

  const providerMap = new Map<string, LlmUsageSummary["byProvider"][number]>();
  const taskMap = new Map<string, LlmUsageSummary["byTask"][number]>();

  for (const row of byProvider) {
    const provider = providerMap.get(row.provider) || {
      provider: row.provider,
      calls: 0,
      failed: 0,
      totalTokens: 0,
      avgLatencyMs: 0
    };
    const task = taskMap.get(row.task) || {
      task: row.task,
      calls: 0,
      failed: 0,
      totalTokens: 0,
      avgLatencyMs: 0
    };
    accumulate(provider, row);
    accumulate(task, row);
    providerMap.set(row.provider, provider);
    taskMap.set(row.task, task);
  }

  const latencyRows = db
    .prepare(`SELECT latency_ms FROM llm_calls ${where} ORDER BY latency_ms ASC`)
    .all(...params) as Array<{ latency_ms: number }>;
  const latencies = latencyRows.map((row) => row.latency_ms);

  const recentErrors = db
    .prepare(
      `
      SELECT created_at, task, provider, model, status_code, error_type, latency_ms
      FROM llm_calls
      WHERE ok = 0 ${since ? "AND created_at >= ?" : ""}
      ORDER BY id DESC
      LIMIT ?
      `
    )
    .all(...(since ? [since, recentLimit] : [recentLimit])) as ErrorRow[];

  return {
    totals: {
      calls: totalsRow.calls || 0,
      succeeded: totalsRow.succeeded || 0,
      failed: totalsRow.failed || 0,
      promptTokens: totalsRow.prompt_tokens || 0,
      completionTokens: totalsRow.completion_tokens || 0,
      totalTokens: totalsRow.total_tokens || 0,
      estimatedCalls: totalsRow.estimated_calls || 0,
      fallbackCalls: totalsRow.fallback_calls || 0
    },
    byProvider: [...providerMap.values()].map((item) => ({
      ...item,
      avgLatencyMs: Math.round(item.avgLatencyMs)
    })),
    byTask: [...taskMap.values()].map((item) => ({
      ...item,
      avgLatencyMs: Math.round(item.avgLatencyMs)
    })),
    latencyMs: {
      p50: percentile(latencies, 0.5),
      p95: percentile(latencies, 0.95),
      max: latencies.length ? latencies[latencies.length - 1]! : 0
    },
    recentErrors: recentErrors.map((row) => ({
      createdAt: row.created_at,
      task: row.task,
      provider: row.provider,
      model: row.model,
      statusCode: row.status_code,
      errorType: row.error_type,
      latencyMs: row.latency_ms
    }))
  };
}

function accumulate(
  target: { calls: number; failed: number; totalTokens: number; avgLatencyMs: number },
  row: AggregateRow
) {
  const previousCalls = target.calls;
  target.calls += row.calls;
  target.failed += row.failed;
  target.totalTokens += row.total_tokens;
  target.avgLatencyMs =
    previousCalls === 0
      ? row.avg_latency
      : (target.avgLatencyMs * previousCalls + row.avg_latency * row.calls) / target.calls;
}

function percentile(sortedValues: number[], p: number) {
  if (sortedValues.length === 0) {
    return 0;
  }
  const index = Math.min(
    sortedValues.length - 1,
    Math.max(0, Math.ceil(sortedValues.length * p) - 1)
  );
  return sortedValues[index] || 0;
}

export function closeUsageStoreForTests() {
  if (cached) {
    try {
      cached.db.close();
    } catch {
      // ignore
    }
    cached = undefined;
  }
}
