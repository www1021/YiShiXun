#!/usr/bin/env node
/**
 * 链路延迟 profiling（本地 7B，零云端 token 成本）。
 *
 * 独立端口起 Python Agent + Node BFF，走真实请求采集分阶段耗时：
 *   - 主对话：请求头到达 / 首个 delta（TTFT）/ 最后一个 delta / evaluation / done
 *   - 课堂回合与教案工作流：从 /api/ai/agent-runs 的 trace 读每个节点 latencyMs
 *   - LLM 用量：/api/ai/usage 按 task 的 avgLatencyMs
 *
 * 用法：
 *   node scripts/experiments/latency_profile.mjs
 *   node scripts/experiments/latency_profile.mjs --model qwen2.5:14b --skip-lesson
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "../..");
const dataDir = path.join(repoRoot, "agent-service", ".profile-data");
const outputPath = path.join(repoRoot, "docs", "experiments", "data", "latency-profile.json");
const agentPort = Number(process.env.PROFILE_AGENT_PORT || 18793);
const bffPort = Number(process.env.PROFILE_BFF_PORT || 18792);
const agentUrl = `http://127.0.0.1:${agentPort}`;
const bffUrl = `http://127.0.0.1:${bffPort}`;
const ollamaUrl = (process.env.OLLAMA_BASE_URL || "http://127.0.0.1:11434").replace(/\/+$/, "");
const modelArgIndex = process.argv.indexOf("--model");
const model = modelArgIndex >= 0 ? process.argv[modelArgIndex + 1] : "qwen2.5:7b";
const skipLesson = process.argv.includes("--skip-lesson");
const chatOnly = process.argv.includes("--chat-only");
const userId = `profile_${Date.now().toString(36)}`;

const children = [];
let stopping = false;

function startProcess(name, command, args, options = {}) {
  const child = spawn(command, args, {
    cwd: options.cwd || repoRoot,
    env: { ...process.env, ...(options.env || {}) },
    stdio: ["ignore", "pipe", "pipe"]
  });
  child.stdout?.on("data", () => {});
  child.stderr?.on("data", (chunk) => {
    const text = chunk.toString();
    if (/error|traceback|failed/i.test(text)) {
      console.error(`[${name}] ${text.trim().slice(0, 300)}`);
    }
  });
  child.on("exit", (code, signal) => {
    if (!stopping && code !== 0 && signal !== "SIGTERM") {
      console.error(`[${name}] 进程提前退出：code=${code} signal=${signal}`);
    }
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

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const round = (value) => Math.round(Number(value || 0) * 1000) / 1000;

async function waitForOk(url, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url, { signal: AbortSignal.timeout(3000) });
      if (response.ok) return;
    } catch { /* not ready */ }
    await sleep(500);
  }
  throw new Error(`${label} 未在 ${timeoutMs}ms 内就绪`);
}

async function api(pathname, options = {}) {
  const response = await fetch(`${bffUrl}${pathname}`, {
    method: options.method || (options.body ? "POST" : "GET"),
    headers: { "content-type": "application/json", "x-user-id": userId },
    body: options.body ? JSON.stringify(options.body) : undefined,
    signal: AbortSignal.timeout(options.timeoutMs || 30000)
  });
  const text = await response.text();
  let body;
  try { body = text ? JSON.parse(text) : undefined; } catch { body = text; }
  if (!response.ok) {
    throw new Error(`${options.method || "GET"} ${pathname} HTTP ${response.status}: ${text.slice(0, 300)}`);
  }
  return body;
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

async function runChat(text, timeoutMs = 180000) {
  const form = new FormData();
  form.append("messages", JSON.stringify([{ role: "user", content: text }]));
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
  if (!response.ok || !response.body) {
    throw new Error(`chat stream HTTP ${response.status}: ${(await response.text()).slice(0, 300)}`);
  }
  const headersAt = Date.now();
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let firstDeltaAt = null;
  let answerReadyAt = null;
  let lastDeltaAt = null;
  let firstArtifactAt = null;
  let evaluationAt = null;
  let doneAt = null;
  let deltaCount = 0;
  let chars = 0;
  let errorMessage = "";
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
      if (parsed.event === "delta" && parsed.data?.content) {
        if (firstDeltaAt === null) firstDeltaAt = at;
        lastDeltaAt = at;
        deltaCount += 1;
        chars += String(parsed.data.content).length;
      } else if (parsed.event === "answer_ready" && answerReadyAt === null) {
        answerReadyAt = at;
      } else if (parsed.event === "artifact" && firstArtifactAt === null) {
        firstArtifactAt = at;
      } else if (parsed.event === "evaluation" && evaluationAt === null) {
        evaluationAt = at;
      } else if (parsed.event === "done") {
        doneAt = at;
      } else if (parsed.event === "error") {
        errorMessage = String(parsed.data?.message || "unknown error");
      }
    }
  }
  return {
    text,
    error: errorMessage,
    totalSeconds: round((Date.now() - startedAt) / 1000),
    headersSeconds: round((headersAt - startedAt) / 1000),
    ttftSeconds: firstDeltaAt === null ? null : round((firstDeltaAt - startedAt) / 1000),
    answerReadySeconds: answerReadyAt === null ? null : round((answerReadyAt - startedAt) / 1000),
    generationSeconds: firstDeltaAt === null || lastDeltaAt === null
      ? null : round((lastDeltaAt - firstDeltaAt) / 1000),
    afterLastDeltaSeconds: lastDeltaAt === null || doneAt === null
      ? null : round((doneAt - lastDeltaAt) / 1000),
    evaluationSeconds: evaluationAt === null || doneAt === null
      ? null : round((doneAt - evaluationAt) / 1000),
    firstArtifactSeconds: firstArtifactAt === null ? null : round((firstArtifactAt - startedAt) / 1000),
    deltaCount,
    visibleChars: chars
  };
}

async function runLesson(timeoutMs = 240000) {
  const body = {
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义",
    duration: "40分钟",
    textbookContext: "人教版五年级下册第四单元《分数的意义》",
    studentProfile: "学生已认识简单的分数，但对单位“1”的理解不牢固。",
    knowledgeBaseIds: [],
    skills: []
  };
  const startedAt = Date.now();
  const response = await fetch(`${bffUrl}/api/lesson-plans/generate/stream`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      accept: "text/event-stream",
      "x-user-id": userId
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs)
  });
  if (!response.ok || !response.body) {
    throw new Error(`lesson stream HTTP ${response.status}`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const phases = [];
  let done = null;
  let errorMessage = "";
  while (true) {
    const { value, done: doneRead } = await reader.read();
    if (doneRead) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      const parsed = parseSseBlock(block);
      if (!parsed) continue;
      if (parsed.event === "phase") {
        phases.push({ phase: parsed.data?.phase || parsed.data?.label || "", atSeconds: round((Date.now() - startedAt) / 1000) });
      } else if (parsed.event === "done") {
        done = parsed.data;
      } else if (parsed.event === "error") {
        errorMessage = String(parsed.data?.message || "unknown error");
      }
    }
  }
  return {
    totalSeconds: round((Date.now() - startedAt) / 1000),
    error: errorMessage,
    phases,
    revisionCount: done?.review?.revisionCount,
    initialScore: done?.review?.initialScore,
    finalScore: done?.review?.finalScore
  };
}

async function main() {
  console.log(`延迟 profiling：模型 ${model} · Agent ${agentUrl} · BFF ${bffUrl}`);
  try {
    const tags = await fetch(`${ollamaUrl}/api/tags`, { signal: AbortSignal.timeout(5000) }).then((r) => r.json());
    const models = (tags.models || []).map((item) => item.name);
    if (!models.some((name) => name === model || name.startsWith(`${model}:`))) {
      throw new Error(`Ollama 未找到模型 ${model}（已有：${models.join(", ")}）`);
    }
  } catch (error) {
    throw new Error(`Ollama 不可用：${error instanceof Error ? error.message : error}`);
  }

  fs.rmSync(dataDir, { recursive: true, force: true });
  fs.mkdirSync(dataDir, { recursive: true });
  startProcess(
    "agent",
    "uv",
    ["run", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(agentPort)],
    { cwd: path.join(repoRoot, "agent-service"), env: { AGENT_DATA_DIR: dataDir } }
  );
  startProcess("bff", path.join(repoRoot, "node_modules", ".bin", "tsx"), ["server/index.ts"], {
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
      AGENT_MEMORY_AUTO_EXTRACT_ENABLED: "0"
    }
  });
  await waitForOk(`${agentUrl}/health`, 60000, "Python Agent");
  await waitForOk(`${bffUrl}/api/health`, 60000, "Node BFF");

  // 预置用户记忆，模拟真实「有记忆」主对话（记忆加载本身也计入 headers 阶段）
  await api("/api/memory/settings", { method: "PUT", body: { enabled: true } });
  await api("/api/memory/profile", {
    method: "PUT",
    body: { content: "- 小学五年级数学教师\n- 偏好数学游戏闯关导入\n- 课堂活动不超过 2 个" }
  });
  for (const item of [
    { text: "我教小学五年级数学", kind: "fact" },
    { text: "我习惯用数学游戏闯关导入新课", kind: "preference" }
  ]) {
    await api("/api/memory/items", { method: "POST", body: item });
  }

  const chats = [];
  for (const text of [
    "用一句话说明分数的意义。",
    "帮我写一段 100 字以内的《分数的意义》课堂导入。"
  ]) {
    const result = await runChat(text);
    chats.push(result);
    console.log(
      `[chat] 总=${result.totalSeconds}s · TTFT=${result.ttftSeconds ?? "—"}s · ` +
        `answer_ready=${result.answerReadySeconds ?? "—"}s · 生成=${result.generationSeconds ?? "—"}s · ` +
        `done 等待=${result.afterLastDeltaSeconds ?? "—"}s · ${result.visibleChars} 字` +
        (result.error ? ` error=${result.error}` : "")
    );
  }

  if (chatOnly) {
    const chatOutputPath = path.join(repoRoot, "docs", "experiments", "data", "latency-profile-chat.json");
    const output = { updatedAt: new Date().toISOString(), model, mode: "chat-only", chats };
    fs.mkdirSync(path.dirname(chatOutputPath), { recursive: true });
    fs.writeFileSync(chatOutputPath, `${JSON.stringify(output, null, 2)}\n`, "utf-8");
    console.log(
      `体感解锁（answer_ready）平均 ${round(chats.reduce((sum, c) => sum + (c.answerReadySeconds || 0), 0) / chats.length)}s · ` +
        `done 平均 ${round(chats.reduce((sum, c) => sum + c.totalSeconds, 0) / chats.length)}s`
    );
    console.log(`written: ${path.relative(repoRoot, chatOutputPath)}`);
    return;
  }

  const classroom = await api("/api/classroom/create", {
    method: "POST",
    body: {
      subject: "数学",
      grade: "五年级",
      topic: "分数的意义",
      classType: "常规课",
      trainingGoal: "引导学生理解分数的意义",
      difficulty: "中等",
      knowledgeBaseIds: []
    }
  });
  const turnStarted = Date.now();
  await api("/api/classroom/teacher-speak", {
    method: "POST",
    body: {
      sessionId: classroom.sessionId,
      teacherText: "同学们，谁能说说分数的意义是什么？"
    },
    timeoutMs: 180000
  });
  const classroomTurnSeconds = round((Date.now() - turnStarted) / 1000);
  console.log(`[classroom] 回合 ${classroomTurnSeconds}s`);

  const lesson = skipLesson ? { skipped: true } : await runLesson();
  if (!lesson.skipped) {
    console.log(
      `[lesson] ${lesson.totalSeconds}s · 修订 ${lesson.revisionCount} 轮 · ` +
        `${lesson.initialScore}→${lesson.finalScore} · ${lesson.phases.length} 个 phase`
    );
  }

  const runs = (await api("/api/ai/agent-runs?limit=20")).runs || [];
  const usage = await api("/api/ai/usage");
  const relevantRuns = runs
    .filter((run) => ["classroom.turn", "lesson.workflow.single", "lesson.workflow.refine"].includes(run.task))
    .map((run) => ({
      task: run.task,
      latencySeconds: round(run.latencyMs / 1000),
      trace: run.trace.map((step) => ({
        node: String(step.resultPreview || step.toolName || step.type || "").split(":")[0],
        ok: step.ok,
        latencySeconds: round((step.latencyMs || 0) / 1000),
        detail: String(step.resultPreview || "").slice(0, 120)
      }))
    }));

  const output = {
    updatedAt: new Date().toISOString(),
    model,
    skipLesson,
    chats,
    classroomTurnSeconds,
    lesson,
    agentRuns: relevantRuns,
    llmUsageByTask: (usage.byTask || []).map((item) => ({
      task: item.task,
      calls: item.calls,
      avgLatencySeconds: round((item.avgLatencyMs || 0) / 1000)
    }))
  };
  fs.mkdirSync(path.dirname(outputPath), { recursive: true });
  fs.writeFileSync(outputPath, `${JSON.stringify(output, null, 2)}\n`, "utf-8");
  console.log(`written: ${path.relative(repoRoot, outputPath)}`);
}

try {
  await main();
} catch (error) {
  console.error(`profiling 失败：${error instanceof Error ? error.stack || error.message : error}`);
  process.exitCode = 1;
} finally {
  await stopAll();
  fs.rmSync(dataDir, { recursive: true, force: true });
}
