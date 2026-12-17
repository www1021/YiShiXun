/**
 * 课堂链路真实模型 A/B：同一套教师脚本，分别打给 AGENT_RUNTIME=node 与 python 的 Node 服务。
 *
 * 支持多主题 × 多轮 × 多重复（EXPERIMENT_SCENARIOS / EXPERIMENT_REPEATS），便于扩大样本后用独立评委盲评。
 *
 * 用法（分别启动两种模式的 Node 服务后运行）：
 *   EXPERIMENT_RUNTIME=node   EXPERIMENT_OUT=docs/experiments/data/classroom-v2-node.json   npx tsx scripts/experiments/classroom_ab.ts
 *   EXPERIMENT_RUNTIME=python EXPERIMENT_OUT=docs/experiments/data/classroom-v2-python.json npx tsx scripts/experiments/classroom_ab.ts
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

type Scenario = { id: string; config: ClassroomConfig; utterances: string[] };

type TurnRecord = {
  index: number;
  teacherText: string;
  durationMs: number;
  actionType: string;
  reactions: StudentReaction[];
  observerTips: string[];
  newEvents: string[];
};

const BASE_URL = (process.env.EXPERIMENT_BASE_URL || "http://127.0.0.1:8787").replace(/\/+$/, "");
const RUNTIME_LABEL = process.env.EXPERIMENT_RUNTIME || "node";
const OUT_PATH =
  process.env.EXPERIMENT_OUT || `docs/experiments/data/classroom-${RUNTIME_LABEL}.json`;
const REPEATS = Math.max(1, Number(process.env.EXPERIMENT_REPEATS || 2));

const SCENARIOS: Scenario[] = [
  {
    id: "fraction",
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
      "如果把一个圆平均分成8份，取其中3份，用分数怎么表示？为什么？",
      "小明吃了一个平均分成4份的蛋糕中的2份，他吃了这个蛋糕的几分之几？"
    ]
  },
  {
    id: "spring",
    config: {
      subject: "语文",
      grade: "初中七年级",
      topic: "朱自清《春》",
      classType: "普通班",
      trainingGoal: "提问训练",
      difficulty: "普通"
    },
    utterances: [
      "同学们，朱自清在《春》里描绘了哪几幅春天的画面？",
      "“小草偷偷地从土里钻出来”这句话用了什么修辞手法？好在哪里？",
      "作者为什么把春天比作“刚落地的娃娃”“小姑娘”“健壮的青年”？",
      "请模仿“春天像……”的句式，自己说一句比喻。"
    ]
  },
  {
    id: "sound",
    config: {
      subject: "科学",
      grade: "小学四年级",
      topic: "声音的传播",
      classType: "普通班",
      trainingGoal: "提问训练",
      difficulty: "普通"
    },
    utterances: [
      "同学们，声音是怎样产生的？谁能用刚才的实验现象说一说？",
      "声音能在哪些物质中传播？真空能不能传声？",
      "为什么宇航员在太空里不能直接面对面说话，需要靠无线电？",
      "如果把闹钟放在玻璃罩里不断抽气，声音会有什么变化？为什么？"
    ]
  }
];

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

function round(value: number) {
  return Math.round(value * 1000) / 1000;
}

function summarizeTurns(turns: TurnRecord[]) {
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
    avgTurnDurationMs: Math.round(
      durations.reduce((sum, value) => sum + value, 0) / Math.max(1, durations.length)
    ),
    reactionCount: reactions.length,
    reactionsPerTurn: round(reactions.length / Math.max(1, turns.length)),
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

async function clearPythonMemory(): Promise<void> {
  const agentUrl = (process.env.EXPERIMENT_AGENT_URL || "").replace(/\/+$/, "");
  if (!agentUrl) {
    return;
  }
  const response = await fetch(
    `${agentUrl}/agent/memory/namespaces?namespace=student_type&exact=false`,
    { method: "DELETE", signal: AbortSignal.timeout(10000) }
  );
  if (!response.ok) {
    console.warn(`[classroom-ab] clear memory failed: HTTP ${response.status}`);
    return;
  }
  const data = (await response.json()) as { removed?: number };
  console.log(`[classroom-ab] cleared python long-term memory before session: removed=${data.removed ?? 0}`);
}

async function runScenario(
  scenario: Scenario,
  repeat: number
): Promise<{ sessionId: string; students: string[]; turns: TurnRecord[] }> {
  // 隔离变量：每个会话开始前清空 Python 长期记忆，避免前一个主题/重复的记忆串入本轮
  await clearPythonMemory();
  const created = await postJson<{
    sessionId: string;
    classroomState: { students: Array<{ id: string; name: string; type: string }> };
  }>(`${BASE_URL}/api/classroom/create`, scenario.config);
  const { sessionId, classroomState } = created;
  const students = classroomState.students.map((student) => `${student.name}(${student.type})`);
  console.log(
    `[classroom-ab] runtime=${RUNTIME_LABEL} scenario=${scenario.id} repeat=${repeat} session=${sessionId} students=${students.join("、")}`
  );

  const turns: TurnRecord[] = [];
  for (const [index, teacherText] of scenario.utterances.entries()) {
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
      console.warn(
        `[classroom-ab] ${scenario.id} r${repeat} turn ${index + 1} failed after ${durationMs}ms`
      );
      continue;
    }
    const durationMs = Date.now() - started;
    turns.push({
      index: index + 1,
      teacherText,
      durationMs,
      actionType: response.teacherAction?.actionType || "unknown",
      reactions: response.studentReactions || [],
      observerTips: response.observerTips || [],
      newEvents: (response.events || []).slice(beforeEvents).map((event) => event.type)
    });
    console.log(
      `[classroom-ab] ${scenario.id} r${repeat} turn ${index + 1}: ${durationMs}ms, reactions=${(response.studentReactions || [])
        .map((item) => `${item.studentName}/${item.studentType}:${item.answerQuality}:${item.generationMode}`)
        .join(", ") || "none"}`
    );
  }
  return { sessionId, students, turns };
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

async function main() {
  const runs: Array<{
    scenarioId: string;
    scenario: Scenario;
    repeat: number;
    sessionId: string;
    students: string[];
    turns: TurnRecord[];
    summary: ReturnType<typeof summarizeTurns>;
  }> = [];

  for (const scenario of SCENARIOS) {
    for (let repeat = 1; repeat <= REPEATS; repeat += 1) {
      const { sessionId, students, turns } = await runScenario(scenario, repeat);
      runs.push({
        scenarioId: scenario.id,
        scenario,
        repeat,
        sessionId,
        students,
        turns,
        summary: summarizeTurns(turns)
      });
    }
  }

  const allTurns = runs.flatMap((run) => run.turns);
  const output = {
    generatedAt: new Date().toISOString(),
    runtime: RUNTIME_LABEL,
    baseUrl: BASE_URL,
    model: process.env.EXPERIMENT_MODEL || "qwen2.5:7b",
    repeats: REPEATS,
    scenarioCount: SCENARIOS.length,
    runs,
    summary: summarizeTurns(allTurns)
  };
  await mkdir(path.dirname(OUT_PATH), { recursive: true });
  await writeFile(OUT_PATH, `${JSON.stringify(output, null, 2)}\n`, "utf8");
  console.log(`[classroom-ab] summary=${JSON.stringify(output.summary)}`);
  console.log(`[classroom-ab] written to ${OUT_PATH}`);
}

main().catch((error) => {
  console.error("[classroom-ab] fatal:", error);
  process.exitCode = 1;
});
