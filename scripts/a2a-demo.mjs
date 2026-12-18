#!/usr/bin/env node
/**
 * YiShiXun A2A 最小 Demo 客户端（零依赖，Node 22+ 原生 fetch）。
 *
 * 演示一次完整的 A2A（Agent-to-Agent）协作：
 *   1. GET /.well-known/agent-card.json 发现远端「教研评审 Agent」的能力与技能；
 *   2. POST /a2a JSON-RPC `message/send` 发送一份教案（默认 blocking=false，先返回 submitted 的 Task）；
 *   3. 轮询 `tasks/get` 观察 Task 状态流转 submitted → working → completed；
 *   4. 读取 Artifact：结构化五维评审（data part）+ 可读 Markdown 报告（text part）。
 *
 * 用法：
 *   npm run a2a:demo                  # 纯 A2A 协议演示（需先启动 Python Agent Service，默认 8790）
 *   npm run a2a:demo -- --blocking    # 同步模式：message/send 直接等评审完成
 *   npm run a2a:demo -- --via-bff     # 改由 Node BFF 作为 A2A 客户端调用，并写入「运行诊断」
 *
 * 环境变量：A2A_AGENT_URL（默认 http://127.0.0.1:8790）、BFF_URL（默认 http://127.0.0.1:8787）、
 *           A2A_DEMO_TIMEOUT_MS（默认 120000）。
 *
 * 说明：这是协议演示，不在产品主链路中；课堂 / 教案仍走内部工作流与 MCP 工具。
 */
import process from "node:process";

const agentUrl = (process.env.A2A_AGENT_URL || "http://127.0.0.1:8790").replace(/\/+$/, "");
const bffUrl = (process.env.BFF_URL || "http://127.0.0.1:8787").replace(/\/+$/, "");
const timeoutMs = Number(process.env.A2A_DEMO_TIMEOUT_MS || 120000);
const blocking = process.argv.includes("--blocking");
const viaBff = process.argv.includes("--via-bff");

const LESSON_INPUT = {
  subject: "数学",
  grade: "五年级",
  topic: "分数的意义",
  duration: "40分钟",
  textbookContext: "人教版五年级下册第四单元《分数的意义》",
  studentProfile: "学生已认识简单的分数，但对单位“1”的理解不牢固，需要在具体情境中建立整体与部分的关系。"
};

const LESSON_DRAFT = {
  title: "分数的意义 教学设计",
  sections: [
    {
      heading: "教学目标",
      bullets: [
        "1. 结合分物情境理解单位“1”和分数的意义，能用自己的话说明分数表示“部分与整体”的关系。",
        "2. 能结合具体例子说出分数的分子、分母表示的含义。",
        "3. 在分一分、说一说的活动中体会数学与生活的联系。"
      ]
    },
    {
      heading: "教学重难点",
      bullets: [
        "重点：理解单位“1”和分数的意义。",
        "难点：在具体情境中准确找出单位“1”，理解部分与整体的关系。"
      ]
    },
    {
      heading: "学情分析",
      body: "学生已经初步认识分数，能读写简单分数，但对单位“1”的理解停留在“一个物体”，需要在多个物体组成一个整体的情境中建立概念。"
    },
    {
      heading: "教学过程",
      bullets: [
        "1. 导入（5 分钟）：用 4 个苹果平均分给 2 人的情境引出“分什么、怎么分、每份是多少”。",
        "2. 新授（18 分钟）：学生动手分一分，比较 4 个苹果的 1/2 与 1 个苹果的 1/2，讨论单位“1”可以是一个物体也可以是一个整体。",
        "3. 练习（12 分钟）：分层完成看图写分数、找单位“1”的练习，教师巡视收集典型错误。",
        "4. 总结（5 分钟）：学生用自己的话说说什么是分数，教师板书结构化总结。"
      ]
    },
    {
      heading: "评价设计",
      bullets: [
        "1. 课堂提问：能否结合例子说清单位“1”与分数的意义。",
        "2. 练习反馈：能否正确找出单位“1”并写出对应分数。",
        "3. 同伴互评：能指出同伴回答中的依据与不足。"
      ]
    },
    {
      heading: "作业设计",
      bullets: [
        "1. 基础题：完成教材练习第 1-2 题。",
        "2. 拓展题：举一个生活中用到分数的例子，并说明单位“1”是什么。"
      ]
    }
  ],
  sourceNote: "A2A 演示用教案，由客户端脚本发送给教研评审 Agent。"
};

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function printCard(card) {
  console.log("\n① Agent Card（GET /.well-known/agent-card.json）");
  console.log(`   名称：${card.name}`);
  console.log(`   协议版本：${card.protocolVersion} · 传输：${card.preferredTransport || "—"}`);
  console.log(`   端点：${card.url}`);
  console.log(`   能力：${JSON.stringify(card.capabilities || {})}`);
  for (const skill of card.skills || []) {
    console.log(`   技能：${skill.id} — ${skill.name || ""}（${(skill.tags || []).join("、")}）`);
  }
}

function printReview(review) {
  const critique = review.critique || {};
  console.log("\n④ Artifact（教研评审报告）");
  console.log(
    `   综合得分：${review.overallScore ?? "—"} · 来源：${review.source ?? "—"}${
      review.provider || review.model ? ` · 模型：${review.provider || ""}/${review.model || ""}` : ""
    }`
  );
  for (const dim of critique.dimensions || []) {
    console.log(`   - ${dim.name}：${dim.score}（${dim.comment || ""}）`);
  }
  const issues = critique.issues || [];
  const suggestions = critique.suggestions || [];
  console.log(`   主要问题（${issues.length}）：`);
  for (const item of issues) {
    console.log(`     · ${item}`);
  }
  console.log(`   修改建议（${suggestions.length}）：`);
  for (const item of suggestions) {
    console.log(`     · ${item}`);
  }
  if (review.reportText) {
    console.log("\n   —— 可读报告（text part 前 6 行）——");
    for (const line of review.reportText.split("\n").slice(0, 6)) {
      console.log(`   ${line}`);
    }
  }
}

async function runRawA2a() {
  console.log(`A2A 最小 Demo · 远端 Agent：${agentUrl}`);

  const cardResponse = await fetch(`${agentUrl}/.well-known/agent-card.json`, {
    signal: AbortSignal.timeout(10000)
  });
  if (!cardResponse.ok) {
    throw new Error(`获取 Agent Card 失败：HTTP ${cardResponse.status}`);
  }
  const card = await cardResponse.json();
  printCard(card);
  if (!(card.skills || []).some((skill) => skill.id === "lesson_review")) {
    throw new Error("Agent Card 中没有 lesson_review 技能");
  }

  const rpcId = `req-${Date.now()}`;
  const message = {
    role: "user",
    messageId: `msg-${Date.now()}`,
    parts: [
      {
        kind: "data",
        data: { skill: "lesson_review", lessonInput: LESSON_INPUT, draft: LESSON_DRAFT }
      }
    ]
  };
  console.log(
    `\n② message/send（JSON-RPC 2.0 · POST /a2a · blocking=${blocking ? "true" : "false"}）`
  );
  const sendStarted = Date.now();
  const sendResponse = await fetch(`${agentUrl}/a2a`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: rpcId,
      method: "message/send",
      params: {
        message,
        configuration: { acceptedOutputModes: ["application/json", "text/plain"], blocking }
      }
    }),
    signal: AbortSignal.timeout(timeoutMs)
  });
  const sendPayload = await sendResponse.json();
  if (sendPayload.error) {
    throw new Error(`JSON-RPC 错误 ${sendPayload.error.code}: ${sendPayload.error.message}`);
  }
  let task = sendPayload.result;
  console.log(`   Task：${task.id} · state=${task.status?.state}`);

  if (!blocking) {
    console.log("\n③ tasks/get 轮询 Task 状态");
    const seen = new Set([task.status?.state]);
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      await sleep(1000);
      const pollResponse = await fetch(`${agentUrl}/a2a`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: `poll-${Date.now()}`,
          method: "tasks/get",
          params: { id: task.id }
        }),
        signal: AbortSignal.timeout(10000)
      });
      const pollPayload = await pollResponse.json();
      if (pollPayload.error) {
        throw new Error(`tasks/get 错误 ${pollPayload.error.code}: ${pollPayload.error.message}`);
      }
      task = pollPayload.result;
      const state = task.status?.state;
      if (!seen.has(state)) {
        seen.add(state);
        console.log(`   state → ${state}（${task.status?.timestamp || ""}）`);
      }
      if (state === "completed" || state === "failed" || state === "canceled") {
        break;
      }
    }
  }
  if (task.status?.state !== "completed") {
    const reason = task.status?.message?.parts?.[0]?.text || task.status?.state || "未知状态";
    throw new Error(`任务未完成：${reason}`);
  }
  const transitions = (task.metadata?.stateTransitions || [])
    .map((item) => item.state)
    .join(" → ");
  console.log(
    `   状态流转：${transitions} · 耗时 ${task.metadata?.latencyMs ?? "—"}ms · 总耗时 ${
      Date.now() - sendStarted
    }ms`
  );

  const artifact = (task.artifacts || [])[0];
  if (!artifact) {
    throw new Error("Task 完成但没有返回 Artifact");
  }
  const dataPart = (artifact.parts || []).find((part) => (part.kind || part.type) === "data");
  const textPart = (artifact.parts || []).find((part) => (part.kind || part.type) === "text");
  printReview({
    critique: dataPart?.data || {},
    reportText: textPart?.text || "",
    overallScore: task.metadata?.overallScore ?? dataPart?.data?.overallScore ?? null,
    source: task.metadata?.source ?? dataPart?.data?.source ?? null,
    provider: task.metadata?.provider,
    model: task.metadata?.model
  });
  console.log("\n✓ A2A 协作完成：Agent Card 发现 → message/send → tasks/get → Artifact");
  console.log("  提示：npm run a2a:demo -- --via-bff 可让 Node BFF 作为 A2A 客户端调用，并写入「运行诊断」。");
}

async function runViaBff() {
  console.log(`A2A 最小 Demo（经 Node BFF）· BFF：${bffUrl}`);
  const cardResponse = await fetch(`${bffUrl}/api/a2a/agent-card`, {
    signal: AbortSignal.timeout(10000)
  });
  const cardPayload = await cardResponse.json();
  if (!cardResponse.ok || !cardPayload?.card) {
    throw new Error(`BFF 获取 Agent Card 失败：${cardPayload?.message || cardResponse.status}`);
  }
  printCard(cardPayload.card);

  console.log("\n② POST /api/a2a/lesson-review（BFF 作为 A2A 客户端 → Python 教研评审 Agent）");
  const response = await fetch(`${bffUrl}/api/a2a/lesson-review`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ lessonInput: LESSON_INPUT, draft: LESSON_DRAFT }),
    signal: AbortSignal.timeout(timeoutMs)
  });
  const payload = await response.json();
  if (!response.ok || !payload?.ok) {
    throw new Error(payload?.message || `A2A 教研评审失败：HTTP ${response.status}`);
  }
  console.log(`   Task：${payload.task?.id} · state=${payload.task?.state}`);
  printReview(payload.review || {});
  console.log("\n✓ 已写入「运行诊断」：任务 a2a.lesson_review（含 Agent Card 发现、critic、message/send 轨迹）");
}

try {
  if (viaBff) {
    await runViaBff();
  } else {
    await runRawA2a();
  }
} catch (error) {
  console.error(`\n✗ A2A Demo 失败：${error instanceof Error ? error.message : String(error)}`);
  process.exitCode = 1;
}
