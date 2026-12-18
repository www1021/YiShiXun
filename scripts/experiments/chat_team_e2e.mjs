#!/usr/bin/env node
/**
 * 主对话 A2A 多智能体协同端到端验证（本地 7B，零云端 token）。
 * 独立端口起 Agent + BFF，发一个复杂教学问题，校验 SSE agent_event 的
 * 子智能体进度（学情 / 评审 / 资源）、聚合 context 注入回答、运行记录落库。
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "../..");
const dataDir = path.join(repoRoot, "agent-service", ".e2e-team-data");
const outputPath = path.join(repoRoot, "docs", "experiments", "data", "chat-team-e2e.json");
const agentPort = 18795;
const bffPort = 18794;
const agentUrl = `http://127.0.0.1:${agentPort}`;
const bffUrl = `http://127.0.0.1:${bffPort}`;
const ollamaUrl = (process.env.OLLAMA_BASE_URL || "http://127.0.0.1:11434").replace(/\/+$/, "");
const model = "qwen2.5:7b";
const userId = `e2e_team_${Date.now().toString(36)}`;
const children = [];
let stopping = false;

function start(name, command, args, options = {}) {
  const child = spawn(command, args, {
    cwd: options.cwd || repoRoot,
    env: { ...process.env, ...(options.env || {}) },
    stdio: ["ignore", "pipe", "pipe"]
  });
  child.stderr?.on("data", (chunk) => {
    const text = chunk.toString();
    if (/error|traceback/i.test(text)) console.error(`[${name}] ${text.slice(0, 300)}`);
  });
  children.push(child);
  return child;
}
async function stopAll() {
  if (stopping) return;
  stopping = true;
  await Promise.all(
    children.map(
      (child) =>
        new Promise((resolve) => {
          if (child.exitCode !== null || child.killed) return resolve();
          const timer = setTimeout(() => {
            try { child.kill("SIGKILL"); } catch { /* ignore */ }
            resolve();
          }, 3000);
          child.once("exit", () => { clearTimeout(timer); resolve(); });
          try { child.kill("SIGTERM"); } catch { clearTimeout(timer); resolve(); }
        })
    )
  );
}
process.on("SIGINT", async () => { await stopAll(); process.exit(130); });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const round = (value) => Math.round(Number(value || 0) * 100) / 100;
async function waitForOk(url, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url, { signal: AbortSignal.timeout(3000) });
      if (response.ok) return;
    } catch { /* not ready */ }
    await sleep(500);
  }
  throw new Error(`${label} 未就绪`);
}
function parseSseBlock(block) {
  let event = "message";
  const dataLines = [];
  for (const line of block.split(/\r?\n/)) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
  }
  if (!dataLines.length) return null;
  try { return { event, data: JSON.parse(dataLines.join("\n")) }; } catch { return null; }
}
async function api(pathname) {
  const response = await fetch(`${bffUrl}${pathname}`, {
    headers: { "x-user-id": userId },
    signal: AbortSignal.timeout(15000)
  });
  return response.json();
}

async function runChat(question, timeoutMs = 240000) {
  const form = new FormData();
  form.append("messages", JSON.stringify([{ role: "user", content: question }]));
  form.append("enableThinking", "false");
  form.append("knowledgeBaseIds", "[]");
  form.append("trainingType", "教案诊断");
  const startedAt = Date.now();
  const response = await fetch(`${bffUrl}/api/chat/stream`, {
    method: "POST",
    headers: { "x-user-id": userId },
    body: form,
    signal: AbortSignal.timeout(timeoutMs)
  });
  if (!response.ok || !response.body) throw new Error(`chat HTTP ${response.status}`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const events = [];
  let answerReadyAt = null;
  let firstDeltaAt = null;
  let doneAt = null;
  let content = "";
  let error = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let boundary = buffer.indexOf("\n\n");
    while (boundary >= 0) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      boundary = buffer.indexOf("\n\n");
      const parsed = parseSseBlock(block);
      if (!parsed) continue;
      const at = Date.now();
      events.push({ event: parsed.event, atSeconds: round((at - startedAt) / 1000) });
      if (parsed.event === "delta" && parsed.data?.content) {
        if (firstDeltaAt === null) firstDeltaAt = at;
        content += String(parsed.data.content);
      } else if (parsed.event === "agent_event") {
        events.at(-1).data = parsed.data;
      } else if (parsed.event === "answer_ready") {
        answerReadyAt = at;
      } else if (parsed.event === "done") {
        doneAt = at;
        events.at(-1).team = parsed.data?.team;
      } else if (parsed.event === "error") {
        error = String(parsed.data?.message || "error");
      }
    }
  }
  return {
    question,
    error,
    totalSeconds: round((Date.now() - startedAt) / 1000),
    firstDeltaSeconds: firstDeltaAt === null ? null : round((firstDeltaAt - startedAt) / 1000),
    answerReadySeconds: answerReadyAt === null ? null : round((answerReadyAt - startedAt) / 1000),
    doneSeconds: doneAt === null ? null : round((doneAt - startedAt) / 1000),
    agentEvents: events.filter((item) => item.event === "agent_event"),
    answerChars: content.length,
    answerPreview: content.slice(0, 300)
  };
}

async function main() {
  console.log(`主对话多智能体协同 e2e：${agentUrl} / ${bffUrl}`);
  try {
    const tags = await fetch(`${ollamaUrl}/api/tags`, { signal: AbortSignal.timeout(5000) }).then((r) => r.json());
    if (!(tags.models || []).some((item) => item.name === model || item.name.startsWith(`${model}:`))) {
      throw new Error(`Ollama 缺少模型 ${model}`);
    }
  } catch (error) {
    throw new Error(`Ollama 不可用：${error instanceof Error ? error.message : error}`);
  }
  fs.rmSync(dataDir, { recursive: true, force: true });
  fs.mkdirSync(dataDir, { recursive: true });
  start("agent", "uv", ["run", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(agentPort)], {
    cwd: path.join(repoRoot, "agent-service"),
    env: { AGENT_DATA_DIR: dataDir }
  });
  start("bff", path.join(repoRoot, "node_modules", ".bin", "tsx"), ["server/index.ts"], {
    env: {
      PORT: String(bffPort),
      AGENT_RUNTIME: "python",
      AGENT_SERVICE_URL: agentUrl,
      QWEN_BASE_URL: `${ollamaUrl}/v1`,
      QWEN_API_KEY: "ollama",
      QWEN_MODEL: model,
      LLM_DEFAULT_PROVIDER: "qwen",
      LLM_FALLBACK_ORDER: "qwen",
      LLM_TIMEOUT_MS: "90000",
      LLM_MAX_RETRIES: "0",
      LLM_USAGE_DB_PATH: path.join(dataDir, "llm-usage.db"),
      TEAM_TRIGGER_DB_PATH: path.join(dataDir, "team-triggers.db"),
      AGENT_MEMORY_AUTO_EXTRACT_ENABLED: "0"
    }
  });
  await waitForOk(`${agentUrl}/health`, 60000, "Python Agent");
  await waitForOk(`${bffUrl}/api/health`, 60000, "Node BFF");

  const card = await api("/api/a2a/agent-card");
  const skillIds = (card.skills || card.card?.skills || []).map((item) => item.id);
  console.log(`Agent Card 技能：${skillIds.join(", ")}`);

  const team = await runChat("帮我设计《分数的意义》这节课的导入，并说明如何评价学生是否理解单位“1”。");
  console.log(
    `[team] 总=${team.totalSeconds}s · answer_ready=${team.answerReadySeconds}s · ` +
      `agent_event=${team.agentEvents.length} · 回答 ${team.answerChars} 字` +
      (team.error ? ` error=${team.error}` : "")
  );
  for (const event of team.agentEvents) {
    const skills = (event.data?.subtasks || []).map((item) => `${item.skill}:${item.state}`).join(" ");
    const streamCount = (event.data?.streamLog || []).length;
    console.log(
      `  [${event.atSeconds}s] ${event.data?.state || "—"} ${skills} · streamLog=${streamCount}`
    );
  }

  const runs = await api("/api/ai/agent-runs?task=a2a.chat_team&limit=5");
  const teamRun = (runs.runs || [])[0];
  const simple = await runChat("你好");
  console.log(
    `[simple] 总=${simple.totalSeconds}s · agent_event=${simple.agentEvents.length} · 回答 ${simple.answerChars} 字`
  );

  const triggerStats = await api("/api/ai/team-trigger-stats?limit=5");
  console.log(
    `[stats] 判定 ${triggerStats.stats?.total} 次 · 触发 ${triggerStats.stats?.triggered} · ` +
      `规则分布 ${JSON.stringify(triggerStats.stats?.byRule || {})}`
  );
  const finalEvents = team.agentEvents.filter((item) => item.data?.final);
  const firstProgress = team.agentEvents[0]?.data?.subtasks || [];
  const assert = (condition, message) => {
    if (!condition) throw new Error(`断言失败：${message}`);
  };
  assert(skillIds.includes("chat_team"), "Agent Card 缺少 chat_team 技能");
  assert(team.agentEvents.length >= 3, `agent_event 数量不足：${team.agentEvents.length}`);
  assert(firstProgress.length === 3, `首个子任务进度应有 3 个：${firstProgress.length}`);
  assert(
    firstProgress.every((item) => item.state === "working"),
    "三个子智能体应同时进入 working（真并行派发）"
  );
  assert(finalEvents.length === 1, `final 事件应恰好 1 次：${finalEvents.length}`);
  assert(finalEvents[0]?.data?.state === "completed", "协同最终状态应为 completed");
  // 流式输出：首个进度事件应带 3 条 start 文字，final 应带 6 条（3 start + 3 completed）。
  const firstStream = team.agentEvents[0]?.data?.streamLog || [];
  const finalStream = finalEvents[0]?.data?.streamLog || [];
  assert(firstStream.length >= 3, `首个事件应含≥3条 start 文字：${firstStream.length}`);
  assert(
    firstStream.every((item) => item.phase === "start" && item.text),
    "start 条目应带文字"
  );
  assert(finalStream.length === 6, `final 应含 6 条流进展：${finalStream.length}`);
  assert(
    finalStream.filter((item) => item.phase === "completed").length === 3,
    "final 应含 3 条完成文字"
  );
  assert(teamRun?.ok === true, "运行诊断缺少成功的 a2a.chat_team 记录");
  assert((teamRun?.trace || []).length >= 4, `运行记录轨迹不足：${teamRun?.trace?.length}`);
  assert(simple.agentEvents.length === 0, "简单问答不应触发多智能体协同");
  // 可观测：两条对话都记录了判定（复杂触发 + 简单跳过），不存问题原文。
  assert((triggerStats.stats?.total || 0) >= 2, `判定记录数不足：${triggerStats.stats?.total}`);
  assert((triggerStats.stats?.triggered || 0) >= 1, "应记录到触发判定");
  assert((triggerStats.stats?.skipped || 0) >= 1, "应记录到跳过判定");
  assert(
    (triggerStats.recent || []).every((item) => item.questionHash?.length === 16),
    "判定记录应只存 hash，不存问题原文"
  );
  console.log(
    "断言全部通过：并行派发 / 流式文字增量 / 单次 final / 运行记录 / 简单问题不触发 / 判定可观测"
  );

  const output = {
    updatedAt: new Date().toISOString(),
    model,
    userId,
    agentCardSkills: skillIds,
    team,
    teamRun: teamRun
      ? { task: teamRun.task, ok: teamRun.ok, latencyMs: teamRun.latencyMs, steps: teamRun.trace?.length }
      : null,
    triggerStats: triggerStats.stats,
    simple
  };
  fs.mkdirSync(path.dirname(outputPath), { recursive: true });
  fs.writeFileSync(outputPath, `${JSON.stringify(output, null, 2)}\n`, "utf-8");
  console.log(`written: ${path.relative(repoRoot, outputPath)}`);
}

try {
  await main();
} catch (error) {
  console.error(`e2e 失败：${error instanceof Error ? error.stack || error.message : error}`);
  process.exitCode = 1;
} finally {
  await stopAll();
  fs.rmSync(dataDir, { recursive: true, force: true });
}
