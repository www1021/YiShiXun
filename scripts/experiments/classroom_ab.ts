/**
 * 课堂链路真实模型 A/B：同一套教师脚本，分别打给 AGENT_RUNTIME=node 与 python 的 Node 服务。
 *
 * 用法（分别启动两种模式的 Node 服务后运行）：
 *   EXPERIMENT_RUNTIME=node   EXPERIMENT_OUT=docs/experiments/data/classroom-node.json   npx tsx scripts/experiments/classroom_ab.ts
 *   EXPERIMENT_RUNTIME=python EXPERIMENT_OUT=docs/experiments/data/classroom-python.json npx tsx scripts/experiments/classroom_ab.ts
 *
 * 只通过 HTTP 调 Node BFF（/api/classroom/*），因此测到的是包含 Node 契约转换的端到端表现。
 */

import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";

type StudentReaction = {
  studentId: string;
  studentName: string;
  studentType: string;
  content: string;
  eventType: string;
  answerQuality: string;
  generationMode?: "rule" | "llm" | "fallback";
  validationPassed?: boolean;
  validationIssues?: string[];
  agentReason: string;
};

type SpeakResponse = {
  teacherAction: { actionType: string; questionKind?: string; contentFocus?: string };
  studentReactions: StudentReaction[];
  observerTips: string[];
  events: Array<{ type: string; description: string; sourceAgent?: string }>;
  updatedMetrics: Record<string, number>;
  classroomState: { turnCount: number; events?: Array<{ type: string }> };
};

type ClassroomConfig = {
  subject: string;
  grade: string;
  topic: string;
  classType: string;
  trainingGoal: string;
  difficulty: string;
};

const BASE_URL = (process.env.EXPERIMENT_BASE_URL || "http://127.0.0.1:8787").replace(/\/+$/, "");
const RUNTIME_LABEL = process.env.EXPERIMENT_RUNTIME || "node";
const OUT_PATH =
  process.env.EXPERIMENT_OUT || `docs/experiments/data/classroom-${RUNTIME_LABEL}.json`;

const SCENARIO: { config: ClassroomConfig; utterances: string[] } = {
  config: {
    subject: "数学",
    grade: "小学三年级",
    topic: "分数的初步认识",
    classType: "普通班",
    trainingGoal: "提问训练",
    difficulty: "普通"
  },
  utterances: [
    "同学们，把一个蛋糕平均分成4份，每份是这个蛋糕的几分之几？",
    "谁能说说分数表示什么？把一个整体平均分成几份，取其中几份，可以用分数怎么表示？",
    "如果把一个圆平均分成8份，取其中3份，用分数怎么表示？为什么？"
  ]
};

async function postJson<T>(url: string, body: unknown, timeoutMs = 240000): Promise<T> {
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs)
  });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(`POST ${url} -> HTTP ${response.status}: ${text.slice(0, 300)}`);
  }
  return JSON.parse(text) as T;
}

function summarizeTurns(
  turns: Array<{
    index: number;
    teacherText: string;
    durationMs: number;
    reactions: StudentReaction[];
    observerTips: string[];
    newEvents: string[];
  }>
) {
  const reactions = turns.flatMap((turn) => turn.reactions);
  const quality: Record<string, number> = {};
  for (const reaction of reactions) {
    quality[reaction.answerQuality] = (quality[reaction.answerQuality] || 0) + 1;
  }
  const llmCount = reactions.filter((item) => item.generationMode === "llm").length;
  const validationChecked = reactions.filter((item) => item.validationPassed !== undefined);
  const validationPassed = validationChecked.filter((item) => item.validationPassed).length;
  const durations = turns.map((turn) => turn.durationMs);
  return {
    turns: turns.length,
    totalDurationMs: durations.reduce((sum, value) => sum + value, 0),
    avgTurnDurationMs: Math.round(durations.reduce((sum, value) => sum + value, 0) / Math.max(1, durations.length)),
    reactionCount: reactions.length,
    llmReactionCount: llmCount,
    llmReactionRate: reactions.length ? round(llmCount / reactions.length) : 0,
    ruleReactionCount: reactions.filter((item) => item.generationMode === "rule").length,
    fallbackReactionCount: reactions.filter((item) => item.generationMode === "fallback").length,
    validationChecked: validationChecked.length,
    validationPassedRate:
      validationChecked.length > 0 ? round(validationPassed / validationChecked.length) : null,
    qualityDistribution: quality,
    eventsTriggered: turns.flatMap((turn) => turn.newEvents),
    observerTipCount: turns.reduce((sum, turn) => sum + turn.observerTips.length, 0)
  };
}

function round(value: number) {
  return Math.round(value * 1000) / 1000;
}

async function main() {
  const created = await postJson<{
    sessionId: string;
    classroomState: { students: Array<{ id: string; name: string; type: string }> };
  }>(`${BASE_URL}/api/classroom/create`, SCENARIO.config);
  const { sessionId, classroomState } = created;
  console.log(`[classroom-ab] runtime=${RUNTIME_LABEL} session=${sessionId}`);
  console.log(
    `[classroom-ab] students=${classroomState.students
      .map((student) => `${student.name}(${student.type})`)
      .join("、")}`
  );

  const turns: Array<{
    index: number;
    teacherText: string;
    durationMs: number;
    actionType: string;
    reactions: StudentReaction[];
    observerTips: string[];
    newEvents: string[];
  }> = [];

  for (const [index, teacherText] of SCENARIO.utterances.entries()) {
    const started = Date.now();
    const beforeEvents = await countEvents(sessionId);
    let response: SpeakResponse;
    try {
      response = await postJson<SpeakResponse>(`${BASE_URL}/api/classroom/teacher-speak`, {
        sessionId,
        teacherText
      });
    } catch (error) {
      const durationMs = Date.now() - started;
      turns.push({
        index: index + 1,
        teacherText,
        durationMs,
        actionType: "error",
        reactions: [],
        observerTips: [],
        newEvents: [`error: ${error instanceof Error ? error.message.slice(0, 160) : String(error)}`]
      });
      console.warn(`[classroom-ab] turn ${index + 1} failed after ${durationMs}ms`);
      continue;
    }
    const durationMs = Date.now() - started;
    const afterEvents = await countEvents(sessionId);
    const newEvents = response.events
      .slice(beforeEvents)
      .map((event) => event.type);
    // afterEvents 仅用于校验；events 在响应中按时间追加
    void afterEvents;
    turns.push({
      index: index + 1,
      teacherText,
      durationMs,
      actionType: response.teacherAction?.actionType || "unknown",
      reactions: response.studentReactions || [],
      observerTips: response.observerTips || [],
      newEvents
    });
    console.log(
      `[classroom-ab] turn ${index + 1}: ${durationMs}ms, reactions=${(response.studentReactions || [])
        .map((item) => `${item.studentName}/${item.studentType}:${item.answerQuality}:${item.generationMode}`)
        .join(", ") || "none"}`
    );
  }

  const output = {
    generatedAt: new Date().toISOString(),
    runtime: RUNTIME_LABEL,
    baseUrl: BASE_URL,
    scenario: SCENARIO,
    sessionId,
    model: process.env.EXPERIMENT_MODEL || "qwen2.5:7b",
    turns,
    summary: summarizeTurns(turns)
  };
  await mkdir(path.dirname(OUT_PATH), { recursive: true });
  await writeFile(OUT_PATH, `${JSON.stringify(output, null, 2)}\n`, "utf8");
  console.log(`[classroom-ab] summary=${JSON.stringify(output.summary)}`);
  console.log(`[classroom-ab] written to ${OUT_PATH}`);
}

async function countEvents(sessionId: string): Promise<number> {
  const response = await fetch(`${BASE_URL}/api/classroom/${sessionId}`, {
    signal: AbortSignal.timeout(10000)
  });
  if (!response.ok) {
    return 0;
  }
  const data = (await response.json()) as { classroomState?: { events?: unknown[] } };
  return data.classroomState?.events?.length || 0;
}

main().catch((error) => {
  console.error("[classroom-ab] fatal:", error);
  process.exitCode = 1;
});
