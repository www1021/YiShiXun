import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import type { TeamTriggerDecision } from "../a2a/a2aClient.js";
import {
  closeTeamTriggerStoreForTests,
  getTeamTriggerStats,
  listTeamTriggerDecisions,
  recordTeamTriggerDecision,
  updateTeamTriggerOutcome
} from "./teamTriggerStore.js";

function decision(triggered: boolean, rule: string): TeamTriggerDecision {
  return {
    triggered,
    rule: rule as TeamTriggerDecision["rule"],
    signals: {
      length: 40,
      explicit: triggered,
      teachingHint: true,
      deepQuestion: triggered,
      minChars: 60,
      lengthOverThreshold: false,
      memoryInstruction: false
    }
  };
}

test("teamTriggerStore: 记录判定、回填结果并计算空产出率代理指标", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "team-trigger-test-"));
  const previous = process.env.TEAM_TRIGGER_DB_PATH;
  process.env.TEAM_TRIGGER_DB_PATH = path.join(dir, "triggers.db");
  closeTeamTriggerStoreForTests();

  try {
    const idOk = recordTeamTriggerDecision("问题甲", decision(true, "explicit"));
    const idEmpty = recordTeamTriggerDecision("问题乙", decision(true, "long_teaching"));
    recordTeamTriggerDecision("问题丙", decision(false, "too_short"));

    updateTeamTriggerOutcome(idOk, {
      teamState: "completed",
      subagentsOk: 3,
      subagentsTotal: 3,
      contextChars: 800,
      latencyMs: 21000
    });
    updateTeamTriggerOutcome(idEmpty, {
      teamState: "completed",
      subagentsOk: 1,
      subagentsTotal: 3,
      contextChars: 0,
      latencyMs: 19000
    });

    const stats = getTeamTriggerStats();
    assert.equal(stats.total, 3);
    assert.equal(stats.triggered, 2);
    assert.equal(stats.skipped, 1);
    assert.equal(stats.completedOutcomes, 2);
    assert.equal(stats.emptyOutcomeCount, 1);
    assert.equal(stats.emptyOutcomeRate, 0.5);
    assert.equal(stats.byRule.explicit, 1);
    assert.equal(stats.byRule.too_short, 1);

    const recent = listTeamTriggerDecisions(10);
    assert.equal(recent.length, 3);
    assert.ok(recent.every((item) => item.questionHash.length === 16));
    assert.ok(!JSON.stringify(recent).includes("问题甲")); // 不存问题原文
  } finally {
    closeTeamTriggerStoreForTests();
    if (previous === undefined) delete process.env.TEAM_TRIGGER_DB_PATH;
    else process.env.TEAM_TRIGGER_DB_PATH = previous;
    rmSync(dir, { recursive: true, force: true });
  }
});
