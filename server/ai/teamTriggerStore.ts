import Database from "better-sqlite3";
import { createHash } from "node:crypto";
import { mkdirSync } from "node:fs";
import path from "node:path";
import type { TeamTriggerDecision } from "../a2a/a2aClient.js";

/**
 * 多智能体协同「触发判定」的可观测记录。
 *
 * 设计取舍：
 * - 只存问题 hash + 长度，不存原文（隐私友好，也够用于阈值分析）；
 * - 判定与协同结果分两次写：判定时必写，协同完成后回填 outcome（可选）；
 * - 「误触发率」不在这里下结论：负例误判要由 golden 标注集离线评测（见
 *   scripts/experiments/team_trigger_eval.mjs）；这里只提供可观测的代理指标
 *   ——空产出率（触发了但没有有效 context），两者严格区分，避免自证式指标。
 */
export type TeamTriggerOutcome = {
  teamState: string;
  subagentsOk: number;
  subagentsTotal: number;
  contextChars: number;
  latencyMs: number;
};

export type StoredTeamTrigger = {
  id: string;
  questionHash: string;
  questionLength: number;
  triggered: boolean;
  rule: string;
  signals: TeamTriggerDecision["signals"];
  outcome: TeamTriggerOutcome | null;
  createdAt: string;
};

export type TeamTriggerStats = {
  total: number;
  triggered: number;
  skipped: number;
  triggerRate: number;
  completedOutcomes: number;
  emptyOutcomeCount: number;
  emptyOutcomeRate: number;
  byRule: Record<string, number>;
};

let cached: { dbPath: string; db: Database.Database } | undefined;

function getDbPath() {
  return process.env.TEAM_TRIGGER_DB_PATH || path.resolve("data", "team-triggers.db");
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
    CREATE TABLE IF NOT EXISTS team_trigger_decisions (
      id TEXT PRIMARY KEY,
      question_hash TEXT NOT NULL,
      question_length INTEGER NOT NULL,
      triggered INTEGER NOT NULL,
      rule TEXT NOT NULL,
      signals_json TEXT NOT NULL,
      outcome_json TEXT,
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_team_trigger_created_at
      ON team_trigger_decisions(created_at);
    CREATE INDEX IF NOT EXISTS idx_team_trigger_triggered
      ON team_trigger_decisions(triggered);
  `);
  cached = { dbPath, db };
  return db;
}

function questionHash(question: string): string {
  return createHash("sha256").update(question).digest("hex").slice(0, 16);
}

export function recordTeamTriggerDecision(
  question: string,
  decision: TeamTriggerDecision,
  id?: string
): string {
  const recordId = id || `tt_${createHash("sha256").update(`${Date.now()}-${question.length}-${decision.rule}`).digest("hex").slice(0, 16)}`;
  getDb()
    .prepare(
      `INSERT INTO team_trigger_decisions
        (id, question_hash, question_length, triggered, rule, signals_json, outcome_json, created_at)
       VALUES (?, ?, ?, ?, ?, ?, NULL, ?)`
    )
    .run(
      recordId,
      questionHash(question),
      decision.signals.length,
      decision.triggered ? 1 : 0,
      decision.rule,
      JSON.stringify(decision.signals),
      new Date().toISOString()
    );
  return recordId;
}

export function updateTeamTriggerOutcome(
  id: string,
  outcome: TeamTriggerOutcome
): void {
  getDb()
    .prepare(`UPDATE team_trigger_decisions SET outcome_json = ? WHERE id = ?`)
    .run(JSON.stringify(outcome), id);
}

type Row = {
  id: string;
  question_hash: string;
  question_length: number;
  triggered: number;
  rule: string;
  signals_json: string;
  outcome_json: string | null;
  created_at: string;
};

function parseSignals(value: string): TeamTriggerDecision["signals"] {
  try {
    return JSON.parse(value) as TeamTriggerDecision["signals"];
  } catch {
    return {
      length: 0,
      explicit: false,
      teachingHint: false,
      deepQuestion: false,
      minChars: 60,
      lengthOverThreshold: false,
      memoryInstruction: false
    };
  }
}

function parseOutcome(value: string | null): TeamTriggerOutcome | null {
  if (!value) return null;
  try {
    return JSON.parse(value) as TeamTriggerOutcome;
  } catch {
    return null;
  }
}

export function listTeamTriggerDecisions(limit = 20): StoredTeamTrigger[] {
  const safeLimit = Math.max(1, Math.min(100, Math.floor(limit)));
  const rows = getDb()
    .prepare(
      `SELECT * FROM team_trigger_decisions ORDER BY created_at DESC, rowid DESC LIMIT ?`
    )
    .all(safeLimit) as Row[];
  return rows.map((row) => ({
    id: row.id,
    questionHash: row.question_hash,
    questionLength: row.question_length,
    triggered: row.triggered === 1,
    rule: row.rule,
    signals: parseSignals(row.signals_json),
    outcome: parseOutcome(row.outcome_json),
    createdAt: row.created_at
  }));
}

export function getTeamTriggerStats(): TeamTriggerStats {
  const rows = getDb()
    .prepare(`SELECT triggered, rule, outcome_json FROM team_trigger_decisions`)
    .all() as Array<Pick<Row, "triggered" | "rule" | "outcome_json">>;
  const total = rows.length;
  const triggered = rows.filter((row) => row.triggered === 1).length;
  const byRule: Record<string, number> = {};
  for (const row of rows) {
    byRule[row.rule] = (byRule[row.rule] || 0) + 1;
  }
  const outcomes = rows
    .filter((row) => row.triggered === 1)
    .map((row) => parseOutcome(row.outcome_json))
    .filter((outcome): outcome is TeamTriggerOutcome => outcome !== null);
  const emptyOutcomeCount = outcomes.filter(
    (outcome) =>
      outcome.contextChars === 0 ||
      outcome.subagentsOk === 0 ||
      outcome.teamState === "failed"
  ).length;
  const rate = (part: number, whole: number) =>
    whole === 0 ? 0 : Math.round((part / whole) * 1000) / 1000;
  return {
    total,
    triggered,
    skipped: total - triggered,
    triggerRate: rate(triggered, total),
    completedOutcomes: outcomes.length,
    emptyOutcomeCount,
    emptyOutcomeRate: rate(emptyOutcomeCount, outcomes.length),
    byRule
  };
}

export function closeTeamTriggerStoreForTests() {
  if (cached) {
    try {
      cached.db.close();
    } catch {
      // ignore
    }
    cached = undefined;
  }
}
