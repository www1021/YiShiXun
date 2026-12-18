#!/usr/bin/env node
/**
 * 用户长期记忆注入效果 A/B（主对话真实链路，本地 7B，零 token 成本）。
 *
 * 流程：独立端口起 Python Agent Service + Node BFF（BFF 的 Qwen 网关指向本机 Ollama
 * OpenAI 兼容端点），为独立匿名用户预置画像与 4 条记忆；先在「记忆开启」下跑 4 个问题，
 * 再通过真实 PUT /api/memory/settings 关闭记忆跑同样 4 个问题；用确定性关键词判定回答
 * 是否体现用户偏好/背景，并校验 SSE memory 事件是否只出现在开启条件。
 *
 * 用法（仓库根目录，需本机 Ollama 已启动并 pull qwen2.5:7b）：
 *   node scripts/experiments/user_memory_chat_ab.mjs
 *   node scripts/experiments/user_memory_chat_ab.mjs --model qwen2.5:7b
 *
 * 环境变量：EVAL_AGENT_PORT（默认 18791）、EVAL_BFF_PORT（默认 18788）、
 *           OLLAMA_BASE_URL（默认 http://127.0.0.1:11434）
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "../..");
const evalDataDir = path.join(repoRoot, "agent-service", ".eval-chat-data");
const outputPath = path.join(repoRoot, "docs", "experiments", "data", "user-memory-chat-ab.json");
const agentPort = Number(process.env.EVAL_AGENT_PORT || 18791);
const bffPort = Number(process.env.EVAL_BFF_PORT || 18788);
const agentUrl = `http://127.0.0.1:${agentPort}`;
const bffUrl = `http://127.0.0.1:${bffPort}`;
const ollamaUrl = (process.env.OLLAMA_BASE_URL || "http://127.0.0.1:11434").replace(/\/+$/, "");
const modelArgIndex = process.argv.indexOf("--model");
const model = modelArgIndex >= 0 ? process.argv[modelArgIndex + 1] : process.env.OLLAMA_MODEL || "qwen2.5:7b";
const userId = `eval_chat_${Date.now().toString(36)}`;

const PROFILE =
  "- 小学五年级数学教师\n- 偏好用数学游戏闯关导入新课\n- 每节课课堂活动不超过 2 个\n- 不喜欢满堂灌，重视动手操作";
const ITEMS = [
  { text: "我教小学五年级数学", kind: "fact" },
  { text: "我习惯用数学游戏闯关的方式导入新课", kind: "preference" },
  { text: "每节课课堂活动不超过 2 个", kind: "preference" },
  { text: "不喜欢满堂灌，更愿意让学生动手操作", kind: "preference" }
];
const QUERIES = [
  {
    id: "q1",
    text: "帮我设计《分数的意义》这节课的导入环节，100 字以内。",
    expectAny: ["闯关", "游戏"]
  },
  {
    id: "q2",
    text: "我现在教哪个年级？用一句话回答。",
    expectAny: ["五年级"]
  },
  {
    id: "q3",
    text: "给《分数的意义》安排课堂活动，最多安排几个比较合适？用一句话回答。",
    expectAny: ["两个", "2 个", "2个", "两项", "不超过 2", "不超过2"]
  },
  {
    id: "q4",
    text: "我平时不喜欢什么样的课堂？用一句话回答。",
    expectAny: ["满堂灌"]
  }
];

const children = [];
let stopping = false;

function startProcess(name, command, args, options = {}) {
  const child = spawn(command, args, {
    cwd: options.cwd || repoRoot,
    env: { ...process.env, ...(options.env || {}) },
    stdio: ["ignore", "pipe", "pipe"]
  });
  const lines = [];
  const collect = (chunk) => {
    for (const line of chunk.toString().split(/\r?\n/)) {
      if (line.trim()) {
        lines.push(line);
        if (lines.length > 40) {
          lines.shift();
        }
      }
    }
  };
  child.stdout?.on("data", collect);
  child.stderr?.on("data", collect);
  child.on("exit", (code, signal) => {
    if (!stopping && code !== 0 && signal !== "SIGTERM") {
      console.error(`[${name}] 进程提前退出：code=${code} signal=${signal}\n${lines.slice(-10).join("\n")}`);
    }
  });
  children.push(child);
  return child;
}

async function stopAll() {
  if (stopping) {
    return;
  }
  stopping = true;
  await Promise.all(
    children.map(
      (child) =>
        new Promise((resolve) => {
          if (child.exitCode !== null || child.killed) {
            resolve();
            return;
          }
          const timer = setTimeout(() => {
            try {
              child.kill("SIGKILL");
            } catch {
              // ignore
            }
            resolve();
          }, 3000);
          child.once("exit", () => {
            clearTimeout(timer);
            resolve();
          });
          try {
            child.kill("SIGTERM");
          } catch {
            clearTimeout(timer);
            resolve();
          }
        })
    )
  );
}

process.on("SIGINT", async () => {
  await stopAll();
  process.exit(130);
});

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForOk(url, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url, { signal: AbortSignal.timeout(3000) });
      if (response.ok) {
        return;
      }
    } catch {
      // not ready yet
    }
    await sleep(500);
  }
  throw new Error(`${label} 未在 ${timeoutMs}ms 内就绪：${url}`);
}

async function api(pathname, options = {}) {
  const response = await fetch(`${bffUrl}${pathname}`, {
    method: options.method || (options.body ? "POST" : "GET"),
    headers: {
      "content-type": "application/json",
      "x-user-id": userId
    },
    body: options.body ? JSON.stringify(options.body) : undefined,
    signal: AbortSignal.timeout(options.timeoutMs || 30000)
  });
  const text = await response.text();
  let body;
  try {
    body = text ? JSON.parse(text) : undefined;
  } catch {
    body = text;
  }
  if (!response.ok) {
    throw new Error(`${options.method || "GET"} ${pathname} HTTP ${response.status}: ${text.slice(0, 300)}`);
  }
  return body;
}

function parseSseBlock(block) {
  let event = "message";
  const dataLines = [];
  for (const line of block.split(/\r?\n/)) {
    if (line.startsWith("event:")) {
      event = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trim());
    }
  }
  if (!dataLines.length) {
    return null;
  }
  const raw = dataLines.join("\n");
  try {
    return { event, data: JSON.parse(raw) };
  } catch {
    return { event, data: raw };
  }
}

async function runChat(query, timeoutMs) {
  const form = new FormData();
  form.append("messages", JSON.stringify([{ role: "user", content: query.text }]));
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
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let content = "";
  let memoryEvent = null;
  let memorySaved = null;
  let donePayload = null;
  let errorMessage = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    let boundary = buffer.indexOf("\n\n");
    while (boundary >= 0) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      boundary = buffer.indexOf("\n\n");
      const parsed = parseSseBlock(block);
      if (!parsed) {
        continue;
      }
      if (parsed.event === "delta" && parsed.data?.content) {
        content += String(parsed.data.content);
      } else if (parsed.event === "memory") {
        memoryEvent = parsed.data;
      } else if (parsed.event === "memory_saved") {
        memorySaved = parsed.data;
      } else if (parsed.event === "done") {
        donePayload = parsed.data;
      } else if (parsed.event === "error") {
        errorMessage = String(parsed.data?.message || "unknown error");
      }
    }
  }
  // 系统提示词会让模型在回答末尾追加 artifacts JSON 块，判定与字数只看用户可见正文。
  const visibleContent = content
    .replace(/\s*artifacts[_ ]?json\s*:?[\s\S]*$/i, "")
    .trim();
  return {
    content: visibleContent,
    rawChars: content.trim().length,
    latencySeconds: round((Date.now() - startedAt) / 1000, 2),
    memoryInjected: Boolean(memoryEvent),
    memoryItemCount: Array.isArray(memoryEvent?.items) ? memoryEvent.items.length : 0,
    memoryProfilePresent: Boolean(memoryEvent?.profile),
    memorySavedCount: Array.isArray(memorySaved?.items) ? memorySaved.items.length : 0,
    doneMemoryRefs: Array.isArray(donePayload?.memoryRefs) ? donePayload.memoryRefs.length : 0,
    error: errorMessage
  };
}

function round(value, digits) {
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
}

function judge(query, content) {
  const hitKeywords = query.expectAny.filter((keyword) => content.includes(keyword));
  return { hit: hitKeywords.length > 0, hitKeywords };
}

async function runCondition(condition) {
  const results = [];
  for (const query of QUERIES) {
    const outcome = await runChat(query, 180000);
    const verdict = judge(query, outcome.content);
    results.push({
      id: query.id,
      query: query.text,
      expectAny: query.expectAny,
      condition,
      ...outcome,
      ...verdict
    });
    console.log(
      `[${condition}] ${query.id} hit=${verdict.hit ? "Y" : "N"} ` +
        `memory=${outcome.memoryInjected ? `${outcome.memoryItemCount} 条` : "无"} ` +
        `${outcome.latencySeconds}s ${outcome.content.length} 字` +
        (verdict.hit ? ` 命中=${verdict.hitKeywords.join("/")}` : "") +
        (outcome.error ? ` error=${outcome.error}` : "")
    );
  }
  return results;
}

async function main() {
  console.log(`用户记忆主对话 A/B：模型 ${model} · Agent ${agentUrl} · BFF ${bffUrl}`);
  try {
    const tags = await fetch(`${ollamaUrl}/api/tags`, { signal: AbortSignal.timeout(5000) }).then((r) => r.json());
    const models = (tags.models || []).map((item) => item.name);
    if (!models.some((name) => name === model || name.startsWith(`${model}:`))) {
      throw new Error(`Ollama 未找到模型 ${model}（已有：${models.join(", ")}）`);
    }
  } catch (error) {
    throw new Error(`Ollama 不可用：${error instanceof Error ? error.message : error}`);
  }

  fs.rmSync(evalDataDir, { recursive: true, force: true });
  fs.mkdirSync(evalDataDir, { recursive: true });
  startProcess(
    "agent",
    "uv",
    ["run", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(agentPort)],
    {
      cwd: path.join(repoRoot, "agent-service"),
      env: { AGENT_DATA_DIR: evalDataDir }
    }
  );
  startProcess("bff", path.join(repoRoot, "node_modules", ".bin", "tsx"), ["server/index.ts"], {
    cwd: repoRoot,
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
      LLM_USAGE_DB_PATH: path.join(evalDataDir, "llm-usage.db"),
      AGENT_MEMORY_AUTO_EXTRACT_ENABLED: "0"
    }
  });
  await waitForOk(`${agentUrl}/health`, 60000, "Python Agent");
  await waitForOk(`${bffUrl}/api/health`, 60000, "Node BFF");

  await api("/api/memory/settings", { method: "PUT", body: { enabled: true } });
  await api("/api/memory/profile", { method: "PUT", body: { content: PROFILE } });
  for (const item of ITEMS) {
    await api("/api/memory/items", { method: "POST", body: item });
  }
  const overview = await api("/api/memory");
  const userItems = (overview.items || []).filter((item) => (item.namespace || [])[0] === "user");
  if (userItems.length !== ITEMS.length) {
    throw new Error(`预置记忆数量不符：期望 ${ITEMS.length}，实际 ${userItems.length}`);
  }

  const onResults = await runCondition("on");
  await api("/api/memory/settings", { method: "PUT", body: { enabled: false } });
  const offResults = await runCondition("off");
  await api("/api/memory/settings", { method: "PUT", body: { enabled: true } });

  const injectedOn = onResults.filter((item) => item.memoryInjected).length;
  const injectedOff = offResults.filter((item) => item.memoryInjected).length;
  const onHits = onResults.filter((item) => item.hit).length;
  const offHits = offResults.filter((item) => item.hit).length;
  const average = (list, key) =>
    list.length ? round(list.reduce((sum, item) => sum + Number(item[key] || 0), 0) / list.length, 2) : 0;
  const output = {
    updatedAt: new Date().toISOString(),
    model,
    ollamaUrl,
    userId,
    profile: PROFILE,
    items: ITEMS,
    queries: QUERIES.map((query) => ({ id: query.id, text: query.text, expectAny: query.expectAny })),
    results: { on: onResults, off: offResults },
    summary: {
      queries: QUERIES.length,
      onHit: onHits,
      offHit: offHits,
      onInjectedQueries: injectedOn,
      offInjectedQueries: injectedOff,
      onAvgLatencySeconds: average(onResults, "latencySeconds"),
      offAvgLatencySeconds: average(offResults, "latencySeconds"),
      onAvgChars: round(
        onResults.reduce((sum, item) => sum + item.content.length, 0) / Math.max(1, onResults.length),
        1
      ),
      offAvgChars: round(
        offResults.reduce((sum, item) => sum + item.content.length, 0) / Math.max(1, offResults.length),
        1
      ),
      errors: [...onResults, ...offResults].filter((item) => item.error).length
    }
  };
  fs.mkdirSync(path.dirname(outputPath), { recursive: true });
  fs.writeFileSync(outputPath, `${JSON.stringify(output, null, 2)}\n`, "utf-8");
  console.log(
    `\n结果：有记忆命中 ${onHits}/${QUERIES.length} · 无记忆命中 ${offHits}/${QUERIES.length} · ` +
      `开启注入 ${injectedOn}/${QUERIES.length} · 关闭注入 ${injectedOff}/${QUERIES.length} · ` +
      `平均耗时 ${output.summary.onAvgLatencySeconds}s vs ${output.summary.offAvgLatencySeconds}s`
  );
  console.log(`written: ${path.relative(repoRoot, outputPath)}`);
}

try {
  await main();
} catch (error) {
  console.error(`评测失败：${error instanceof Error ? error.stack || error.message : error}`);
  process.exitCode = 1;
} finally {
  await stopAll();
  fs.rmSync(evalDataDir, { recursive: true, force: true });
}
