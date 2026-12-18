#!/usr/bin/env node
/**
 * YiShiXun 端到端冒烟脚本（零依赖，Node 22+ 原生 fetch）。
 *
 * 一条命令起 Python Agent Service + Node BFF，按真实用户路径走一遍：
 *   健康检查 → 运行时/Agent 可达 → 长期记忆（含豆包式用户记忆增改删/开关/显式记住）
 *   → MCP（内置 Node + 第三方 Filesystem）→ A2A（Agent Card + 教研评审 + 运行记录）
 *   → 知识检索 → 建课 → 课堂回合（Python）→ 运行记录落库
 *   → 教案流式生成（Python 反思闭环）→ 运行记录落库
 *
 * 用法：
 *   npm run smoke                 # 完整链路（需本机 Ollama 已 pull qwen2.5:7b 与 bge-m3）
 *   npm run smoke -- --skip-lesson  # 跳过较慢的教案生成（约 45s）
 *
 * 环境变量：
 *   SMOKE_AGENT_PORT（默认 18790）、SMOKE_BFF_PORT（默认 18787）
 *   SMOKE_SKIP_LESSON=1、SMOKE_LESSON_TIMEOUT_MS（默认 240000）
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "..");
const smokeDataDir = path.join(repoRoot, "agent-service", ".smoke-data");
const agentPort = Number(process.env.SMOKE_AGENT_PORT || 18790);
const bffPort = Number(process.env.SMOKE_BFF_PORT || 18787);
const agentUrl = `http://127.0.0.1:${agentPort}`;
const bffUrl = `http://127.0.0.1:${bffPort}`;
const skipLesson =
  process.argv.includes("--skip-lesson") || process.env.SMOKE_SKIP_LESSON === "1";
const lessonTimeoutMs = Number(process.env.SMOKE_LESSON_TIMEOUT_MS || 240000);
// 每次冒烟使用独立匿名用户，避免污染开发库里的个人记忆与画像。
const smokeUserId = `smoke_${Date.now().toString(36)}`;
const otherUserId = `smoke_other_${Date.now().toString(36)}`;

const children = [];
const logs = new Map();
const startedAt = Date.now();
const results = [];

function startProcess(name, command, args, options = {}) {
  const child = spawn(command, args, {
    cwd: options.cwd || repoRoot,
    env: { ...process.env, ...(options.env || {}) },
    stdio: ["ignore", "pipe", "pipe"]
  });
  const lines = [];
  logs.set(name, lines);
  const collect = (chunk) => {
    for (const line of chunk.toString().split(/\r?\n/)) {
      if (line.trim()) {
        lines.push(line);
        if (lines.length > 60) {
          lines.shift();
        }
      }
    }
  };
  child.stdout?.on("data", collect);
  child.stderr?.on("data", collect);
  child.on("exit", (code, signal) => {
    if (!stopping && code !== 0 && signal !== "SIGTERM") {
      console.error(`[${name}] 进程提前退出：code=${code} signal=${signal}`);
    }
  });
  children.push({ name, child });
  return child;
}

let stopping = false;
async function stopAll() {
  if (stopping) {
    return;
  }
  stopping = true;
  await Promise.all(
    children.map(
      ({ child }) =>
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

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForOk(url, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  let lastError = "";
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url, { signal: AbortSignal.timeout(3000) });
      if (response.ok) {
        return;
      }
      lastError = `HTTP ${response.status}`;
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error);
    }
    await sleep(500);
  }
  throw new Error(`${label} 在 ${timeoutMs}ms 内未就绪：${lastError}`);
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: {
      "content-type": "application/json",
      "x-user-id": smokeUserId,
      ...(options.headers || {})
    },
    signal: options.signal || AbortSignal.timeout(30000)
  });
  const text = await response.text();
  let body;
  try {
    body = text ? JSON.parse(text) : {};
  } catch {
    body = { raw: text.slice(0, 300) };
  }
  return { status: response.status, body, text };
}

function assert(condition, message) {
  if (!condition) {
    throw new Error(message);
  }
}

async function step(name, fn) {
  const started = Date.now();
  try {
    const detail = await fn();
    results.push({ name, ok: true, detail: detail || "", ms: Date.now() - started });
    console.log(`✓ ${name}${detail ? ` — ${detail}` : ""} (${Date.now() - started}ms)`);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    results.push({ name, ok: false, detail: message, ms: Date.now() - started });
    console.log(`✗ ${name} — ${message} (${Date.now() - started}ms)`);
    throw error;
  }
}

async function readLessonStream(body) {
  const response = await fetch(`${bffUrl}/api/lesson-plans/generate/stream`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      accept: "text/event-stream",
      "x-user-id": smokeUserId
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(lessonTimeoutMs)
  });
  if (!response.ok || !response.body) {
    throw new Error(`流式接口返回 HTTP ${response.status}`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const state = { done: null, error: null, phaseCount: 0, citationCount: 0 };
  const handleBlock = (block) => {
    let event = "message";
    const dataLines = [];
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith("event:")) {
        event = line.slice(6).trim() || "message";
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).replace(/^ /, ""));
      }
    }
    if (!dataLines.length) {
      return;
    }
    let payload;
    try {
      payload = JSON.parse(dataLines.join("\n"));
    } catch {
      return;
    }
    if (event === "phase") {
      state.phaseCount += 1;
    } else if (event === "citation") {
      state.citationCount += 1;
    } else if (event === "done") {
      state.done = payload;
    } else if (event === "error") {
      state.error = payload?.message || "流式响应出错";
    }
  };
  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      handleBlock(block);
    }
  }
  if (buffer.trim()) {
    handleBlock(buffer);
  }
  return state;
}

function dumpLogs() {
  for (const [name, lines] of logs) {
    if (!lines.length) {
      continue;
    }
    console.log(`\n--- ${name} 最近日志 ---`);
    for (const line of lines.slice(-15)) {
      console.log(line);
    }
  }
}

async function main() {
  console.log(`启动冒烟环境：Python Agent ${agentUrl} · Node BFF ${bffUrl}`);
  // 冒烟使用独立的 Agent 数据目录，避免测试记忆 / 画像刷新污染本地开发数据
  fs.rmSync(smokeDataDir, { recursive: true, force: true });
  fs.mkdirSync(smokeDataDir, { recursive: true });
  startProcess(
    "agent",
    "uv",
    ["run", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(agentPort)],
    {
      cwd: path.join(repoRoot, "agent-service"),
      env: {
        NODE_MCP_URL: `http://127.0.0.1:${bffPort}/mcp`,
        AGENT_DATA_DIR: smokeDataDir
      }
    }
  );
  await waitForOk(`${agentUrl}/health`, 90000, "Python Agent Service");

  startProcess(
    "bff",
    path.join(repoRoot, "node_modules", ".bin", "tsx"),
    ["server/index.ts"],
    {
      env: {
        PORT: String(bffPort),
        AGENT_RUNTIME: "python",
        AGENT_SERVICE_URL: agentUrl
      }
    }
  );
  await waitForOk(`${bffUrl}/api/health`, 30000, "Node BFF");

  const session = { sessionId: "", knowledgeBaseIds: [] };

  await step("Python Agent 健康检查", async () => {
    const { status, body } = await requestJson(`${agentUrl}/health`);
    assert(status === 200 && body.ok === true, `health 返回异常：${JSON.stringify(body).slice(0, 200)}`);
    return `langgraph ${body.langgraph || "?"} · qdrant=${body.qdrantMode || "?"}`;
  });

  await step("Node BFF 默认运行时 = python", async () => {
    const { status, body } = await requestJson(`${bffUrl}/api/health`);
    assert(status === 200 && body.ok === true, "health 未返回 ok");
    assert(body.agentRuntime === "python", `agentRuntime=${body.agentRuntime}，期望 python`);
    return "agentRuntime=python";
  });

  await step("Agent 服务可达", async () => {
    const { status, body } = await requestJson(`${bffUrl}/api/agent/status`);
    assert(status === 200, `status 接口 HTTP ${status}`);
    assert(body?.service?.reachable === true, "Python Agent Service 不可达");
    return `reachable · ${body.service.latencyMs}ms`;
  });

  await step("长期记忆接口可用", async () => {
    const { status, body } = await requestJson(`${bffUrl}/api/memory`);
    assert(status === 200, `记忆接口 HTTP ${status}`);
    assert(body.enabled === true, "长期记忆未启用");
    assert(Array.isArray(body.items), "items 不是数组");
    assert(body.vector?.enabled === true, "长期记忆向量召回未启用");
    assert(body.settings?.enabled !== false, "记忆开关应默认开启");
    assert(
      body.profile && typeof body.profile.content === "string",
      "记忆接口缺少用户画像字段"
    );
    return `${body.total} 条 · ${Object.keys(body.namespaces || {}).length} 个分组 · 向量召回 ${body.vector.model}（${body.vector.embedded} 条已建索引）`;
  });

  await step("豆包式用户记忆：开关 / 新增 / 编辑 / 显式记住 / 跨用户隔离 / 删除（自动清理）", async () => {
    const stamp = Date.now();
    const originalText = `冒烟测试记忆 ${stamp}：偏好情境导入`;
    const created = await requestJson(`${bffUrl}/api/memory/items`, {
      method: "POST",
      body: JSON.stringify({ text: originalText, kind: "preference" })
    });
    assert(
      created.status === 201 || created.status === 200,
      `新增记忆 HTTP ${created.status}: ${created.body?.message || ""}`
    );
    assert(created.body?.stored === true, `新增记忆未保存：${JSON.stringify(created.body).slice(0, 160)}`);
    const key = created.body?.key;
    assert(typeof key === "string" && key, "新增记忆缺少 key");

    const overview = await requestJson(`${bffUrl}/api/memory`);
    const userNamespace = `user/${smokeUserId}`;
    const found = (overview.body?.items || []).find(
      (item) => item.key === key && (item.namespace || []).join("/") === userNamespace
    );
    assert(found, `新增记忆未出现在 /api/memory 的 ${userNamespace} 分组`);

    // 多用户隔离：另一个匿名用户看不到这条记忆，也不能删除它
    const otherOverview = await requestJson(`${bffUrl}/api/memory`, {
      headers: { "x-user-id": otherUserId }
    });
    assert(
      otherOverview.status === 200 &&
        !(otherOverview.body?.items || []).some((item) => item.key === key),
      "其他用户看到了不属于自己的记忆"
    );
    const crossDelete = await requestJson(
      `${bffUrl}/api/memory/items/${encodeURIComponent(key)}?namespace=user&namespace=${encodeURIComponent(smokeUserId)}`,
      { method: "DELETE", headers: { "x-user-id": otherUserId } }
    );
    assert(crossDelete.status === 403, `跨用户删除记忆应返回 403，实际 ${crossDelete.status}`);

    const editedText = `冒烟测试记忆 ${stamp}：偏好情境导入与小组讨论`;
    const patched = await requestJson(`${bffUrl}/api/memory/items/${encodeURIComponent(key)}`, {
      method: "PATCH",
      body: JSON.stringify({ namespace: ["user", smokeUserId], text: editedText, kind: "fact" })
    });
    assert(
      patched.status === 200 && patched.body?.updated === true,
      `编辑记忆失败：${patched.body?.message || patched.status}`
    );

    const off = await requestJson(`${bffUrl}/api/memory/settings`, {
      method: "PUT",
      body: JSON.stringify({ enabled: false })
    });
    assert(off.status === 200 && off.body?.enabled === false, "关闭记忆开关失败");
    const blocked = await requestJson(`${bffUrl}/api/memory/items`, {
      method: "POST",
      body: JSON.stringify({ text: `关闭期间不应写入 ${stamp}`, kind: "note" })
    });
    assert(
      blocked.body?.stored === false && blocked.body?.reason === "disabled",
      `关闭开关后仍写入了记忆：${JSON.stringify(blocked.body).slice(0, 160)}`
    );
    const on = await requestJson(`${bffUrl}/api/memory/settings`, {
      method: "PUT",
      body: JSON.stringify({ enabled: true })
    });
    assert(on.status === 200 && on.body?.enabled === true, "重新开启记忆开关失败");

    const ingest = await requestJson(`${agentUrl}/agent/memory/ingest`, {
      method: "POST",
      body: JSON.stringify({
        text: `记住：冒烟测试记忆 ${stamp} 上课用情境导入`,
        source: "explicit"
      })
    });
    assert(
      ingest.status === 200 && ingest.body?.explicit === true,
      `显式记住指令未被识别：${JSON.stringify(ingest.body).slice(0, 160)}`
    );
    const saved = Array.isArray(ingest.body?.saved) ? ingest.body.saved : [];
    assert(saved.length >= 1 && saved[0]?.key, "显式记住指令没有写入记忆");

    const deleted = await requestJson(
      `${bffUrl}/api/memory/items/${encodeURIComponent(key)}?namespace=user&namespace=${encodeURIComponent(smokeUserId)}`,
      { method: "DELETE" }
    );
    assert(
      deleted.status === 200 && deleted.body?.deleted === true,
      `删除记忆失败：${deleted.body?.message || deleted.status}`
    );
    for (const item of saved) {
      if (item?.key) {
        await requestJson(
          `${bffUrl}/api/memory/items/${encodeURIComponent(item.key)}?namespace=user&namespace=${encodeURIComponent(smokeUserId)}`,
          { method: "DELETE" }
        );
      }
    }
    return `新增/编辑/关闭拦截/重新开启/显式记住 ${saved.length} 条/跨用户隔离 403/清理完成`;
  });

  await step("MCP：内置 Node + 第三方 Filesystem 服务器", async () => {
    const { status, body } = await requestJson(`${bffUrl}/api/mcp/servers?fresh=1`, {
      signal: AbortSignal.timeout(40000)
    });
    assert(status === 200, `MCP 服务器接口 HTTP ${status}: ${body?.message || ""}`);
    assert(body.enabled === true, "MCP 未启用");
    const servers = Array.isArray(body.servers) ? body.servers : [];
    const node = servers.find((item) => item.id === "node");
    const filesystem = servers.find((item) => item.id === "filesystem");
    assert(node && node.status === "ok", `内置 Node MCP 不可用：${node?.error || "未配置"}`);
    assert(node.toolCount >= 5, `Node MCP 工具数不足：${node?.toolCount}`);
    assert(
      filesystem && filesystem.status === "ok",
      `第三方 Filesystem MCP 不可用：${filesystem?.error || "未配置"}`
    );

    const nodeCall = await requestJson(`${bffUrl}/api/mcp/call`, {
      method: "POST",
      body: JSON.stringify({ name: "list_classroom_sessions", arguments: {} })
    });
    assert(
      nodeCall.status === 200 && nodeCall.body?.result?.isError === false,
      `Node MCP 工具调用失败：${nodeCall.body?.message || nodeCall.status}`
    );

    const fsCall = await requestJson(`${bffUrl}/api/mcp/call`, {
      method: "POST",
      body: JSON.stringify({
        server: "filesystem",
        name: "list_directory",
        arguments: { path: filesystem.target }
      })
    });
    assert(fsCall.status === 200, `Filesystem MCP 调用 HTTP ${fsCall.status}: ${fsCall.body?.message || ""}`);
    const text = (fsCall.body?.result?.content || []).map((item) => item.text || "").join("\n");
    assert(text.includes("示例教研资料"), `Filesystem MCP 未返回示例文件：${text.slice(0, 120)}`);
    return `node ${node.toolCount} 工具 · filesystem ${filesystem.toolCount} 工具 · 读取到示例资料`;
  });

  await step("A2A：Agent Card 发现 + 教研评审协作（协议演示）", async () => {
    const card = await requestJson(`${agentUrl}/.well-known/agent-card.json`);
    assert(card.status === 200, `Agent Card HTTP ${card.status}`);
    assert(
      (card.body?.skills || []).some((skill) => skill.id === "lesson_review"),
      "Agent Card 缺少 lesson_review 技能"
    );
    const teamSkills = ["chat_team", "student_analyst", "lesson_critic", "resource_scout"];
    assert(
      teamSkills.every((id) => (card.body?.skills || []).some((skill) => skill.id === id)),
      `Agent Card 缺少多智能体协同技能：${teamSkills.join(", ")}`
    );
    assert(String(card.body?.url || "").endsWith("/a2a"), `Agent Card url 异常：${card.body?.url}`);
    const a2aStarted = Date.now();
    const review = await requestJson(`${bffUrl}/api/a2a/lesson-review`, {
      method: "POST",
      body: JSON.stringify({
        lessonInput: {
          subject: "数学",
          grade: "五年级",
          topic: "分数的意义",
          studentProfile: "学生已认识简单分数，但对单位“1”理解不稳固。"
        },
        draft: {
          title: "分数的意义 教学设计",
          sections: [
            { heading: "教学目标", bullets: ["理解单位“1”", "能举例说明分数"] },
            { heading: "教学重难点", bullets: ["重点：理解分数的意义"] },
            { heading: "学情分析", body: "学生对单位“1”理解不稳固。" },
            { heading: "教学过程", bullets: ["导入 5 分钟", "新授 15 分钟", "练习 12 分钟", "总结 3 分钟"] },
            { heading: "评价设计", bullets: ["课堂提问与练习反馈"] },
            { heading: "作业设计", bullets: ["完成课后第 1-2 题"] }
          ]
        }
      }),
      signal: AbortSignal.timeout(150000)
    });
    assert(
      review.status === 200 && review.body?.ok === true,
      `A2A 教研评审失败：${review.body?.message || review.status}`
    );
    assert(review.body?.task?.state === "completed", `A2A 任务状态异常：${review.body?.task?.state}`);
    assert(typeof review.body?.review?.overallScore === "number", "A2A Artifact 缺少 overallScore");
    const dimensions = review.body?.review?.critique?.dimensions || [];
    assert(dimensions.length >= 5, `A2A 五维评分数量不足：${dimensions.length}`);
    assert(
      String(review.body?.review?.reportText || "").includes("教研评审报告"),
      "A2A Artifact 缺少可读报告文本"
    );
    const runs = await requestJson(`${bffUrl}/api/ai/agent-runs?limit=10`);
    const run = (runs.body?.runs || []).find(
      (item) =>
        item.task === "a2a.lesson_review" &&
        new Date(item.createdAt).getTime() >= a2aStarted - 2000
    );
    assert(run, "未找到本次冒烟产生的 a2a.lesson_review 运行记录");
    assert(run.trace?.length >= 3, `A2A 运行记录轨迹不足：${run.trace?.length}`);
    return `${card.body.name} · ${review.body.task.id} · 综合得分 ${review.body.review.overallScore} · ${Date.now() - a2aStarted}ms · 运行记录 ${run.trace.length} 步`;
  });

  await step("知识库列表与检索", async () => {
    const bases = await requestJson(`${bffUrl}/api/knowledge/bases`);
    const list = Array.isArray(bases.body?.bases) ? bases.body.bases : [];
    const kb = list.find((item) => typeof item?.id === "string" && item.id.startsWith("kb_"));
    session.knowledgeBaseIds = kb ? [kb.id] : [];
    const { status, body } = await requestJson(`${bffUrl}/api/knowledge/search`, {
      method: "POST",
      body: JSON.stringify({
        query: "分数的意义 教学设计",
        knowledgeBaseIds: session.knowledgeBaseIds,
        topK: 3
      })
    });
    assert(status === 200, `检索接口 HTTP ${status}`);
    assert(Array.isArray(body.citations), "citations 不是数组");
    return `${session.knowledgeBaseIds.length ? "kb_ 走 Python RAG" : "本地知识库"} · ${body.citations.length} 条引用`;
  });

  await step("创建虚拟课堂", async () => {
    const { status, body } = await requestJson(`${bffUrl}/api/classroom/create`, {
      method: "POST",
      body: JSON.stringify({
        subject: "数学",
        grade: "五年级",
        topic: "分数的意义",
        classType: "常规课",
        trainingGoal: "引导学生理解分数的意义，能用分数描述部分与整体的关系",
        difficulty: "中等",
        knowledgeBaseIds: session.knowledgeBaseIds
      })
    });
    assert(status === 201 || status === 200, `建课 HTTP ${status}: ${body?.message || ""}`);
    assert(typeof body.sessionId === "string" && body.sessionId, "缺少 sessionId");
    assert((body.classroomState?.students || []).length >= 3, "虚拟学生数量不足");
    session.sessionId = body.sessionId;
    return `${body.classroomState.students.length} 名学生 · session=${body.sessionId.slice(0, 8)}`;
  });

  await step("课堂回合（Python LangGraph）", async () => {
    const turnStarted = Date.now();
    const { status, body } = await requestJson(
      `${bffUrl}/api/classroom/teacher-speak`,
      {
        method: "POST",
        body: JSON.stringify({
          sessionId: session.sessionId,
          teacherText: "同学们，谁能说说分数的意义是什么？能举个例子吗？"
        }),
        signal: AbortSignal.timeout(180000)
      }
    );
    assert(status === 200, `课堂回合 HTTP ${status}: ${body?.message || ""}`);
    const state = body.classroomState;
    assert(state && Array.isArray(state.timeline), "响应缺少 classroomState.timeline");
    const spoken = state.timeline.filter((item) => item.role === "student");
    assert(spoken.length > 0, "本轮没有学生回应");
    const memoryRefs = Array.isArray(body.memoryRefs) ? body.memoryRefs : [];
    return `${Date.now() - turnStarted}ms · 学生发言 ${spoken.length} 条 · 引用记忆 ${memoryRefs.length} 条`;
  });

  await step("课堂运行记录写入 /api/ai/agent-runs", async () => {
    const { status, body } = await requestJson(`${bffUrl}/api/ai/agent-runs?limit=10`);
    assert(status === 200 && Array.isArray(body.runs), "agent-runs 返回异常");
    const run = body.runs.find(
      (item) =>
        item.task === "classroom.turn" &&
        new Date(item.createdAt).getTime() >= startedAt - 2000
    );
    assert(run, "未找到本次冒烟产生的 classroom.turn 运行记录");
    assert(run.trace?.length > 0, "运行记录缺少轨迹步骤");
    return `${run.trace.length} 步 · ${run.latencyMs}ms · stoppedBy=${run.stoppedBy}`;
  });

  if (skipLesson) {
    console.log("（已跳过教案流式生成：--skip-lesson）");
  } else {
    await step("教案流式生成（Python 反思闭环）", async () => {
      const lessonStarted = Date.now();
      const state = await readLessonStream({
        subject: "数学",
        grade: "五年级",
        topic: "分数的意义",
        duration: "40分钟",
        textbookContext: "人教版五年级下册第四单元《分数的意义》",
        studentProfile: "学生已认识简单的分数，但对单位“1”的理解不牢固。",
        knowledgeBaseIds: session.knowledgeBaseIds,
        skills: []
      });
      assert(!state.error, `流式返回错误：${state.error}`);
      assert(state.done, "流式响应没有 done 事件");
      const sections = state.done.draft?.sections || [];
      assert(sections.length >= 3, `教案章节不足：${sections.length}`);
      const review = state.done.review;
      assert(review && typeof review.revisionCount === "number", "done 事件缺少 review 评审摘要");
      const externalCitations = (state.done.citations || []).filter(
        (item) => item?.source === "external"
      );
      assert(
        externalCitations.length > 0,
        "教案引用中没有来自外部 MCP（Filesystem）的教研资料"
      );
      return `${Date.now() - lessonStarted}ms · ${sections.length} 章节 · 初评 ${review.initialScore ?? "—"} → 复评 ${review.finalScore ?? "—"} · 修订 ${review.revisionCount} 轮 · ${review.stoppedBy} · 外部 MCP 引用 ${externalCitations.length} 条`;
    });

    await step("备课运行记录写入 /api/ai/agent-runs", async () => {
      const { status, body } = await requestJson(`${bffUrl}/api/ai/agent-runs?limit=10`);
      assert(status === 200 && Array.isArray(body.runs), "agent-runs 返回异常");
      const run = body.runs.find(
        (item) =>
          typeof item.task === "string" &&
          item.task.startsWith("lesson.workflow.") &&
          new Date(item.createdAt).getTime() >= startedAt - 2000
      );
      assert(run, "未找到本次冒烟产生的 lesson.workflow 运行记录");
      assert(run.trace?.length > 0, "备课运行记录缺少轨迹步骤");
      return `${run.task} · ${run.trace.length} 步 · ${run.latencyMs}ms · ${run.stoppedBy}`;
    });
  }

  const failed = results.filter((item) => !item.ok);
  console.log(`\n冒烟完成：${results.length - failed.length}/${results.length} 通过，总耗时 ${((Date.now() - startedAt) / 1000).toFixed(1)}s`);
  if (failed.length) {
    dumpLogs();
    process.exitCode = 1;
  }
}

try {
  await main();
} catch (error) {
  console.error(`\n冒烟失败：${error instanceof Error ? error.message : String(error)}`);
  dumpLogs();
  process.exitCode = 1;
} finally {
  await stopAll();
  fs.rmSync(smokeDataDir, { recursive: true, force: true });
}
