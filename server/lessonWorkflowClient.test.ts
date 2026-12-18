import assert from "node:assert/strict";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import test from "node:test";
import {
  mapPythonLessonResponse,
  runPythonLessonWorkflow,
  streamPythonLessonWorkflow,
  type PythonLessonStepEvent
} from "./lessonWorkflowClient.js";
import type { LessonPlanDraft, LessonPlanInput } from "./lessonPlanService.js";

const INPUT: LessonPlanInput = {
  subject: "数学",
  grade: "五年级",
  topic: "分数的意义",
  duration: "1课时",
  textbookContext: "义务教育数学课程标准（2022年版）",
  studentProfile: "学生已认识分数但对单位“1”理解不稳固。",
  knowledgeBaseIds: ["kb_1"],
  skills: []
};

function pythonResponse(overrides: Record<string, unknown> = {}) {
  return {
    draft: {
      title: "修订版：分数的意义 教学设计",
      sections: [
        { heading: "教学目标", bullets: ["理解单位“1”", "能举例说明分数"] },
        { heading: "学情分析", body: "学生对单位“1”理解不稳固。" },
        { heading: "教学过程", bullets: ["导入 5 分钟", "新授 15 分钟"] },
        { heading: "评价设计", bullets: ["课堂提问与练习反馈"] }
      ],
      sourceNote: "依据课标与教材。"
    },
    draftSource: "llm",
    critique: {
      overallScore: 88,
      source: "llm",
      issues: ["评价设计缺少可观测的量规"],
      suggestions: ["补充评价量表与达标标准"]
    },
    critiques: [
      {
        overallScore: 70,
        source: "llm",
        issues: ["教学过程时间分配不清晰"],
        suggestions: ["为每个环节标注时间"]
      },
      {
        overallScore: 88,
        source: "llm",
        issues: ["评价设计缺少可观测的量规"],
        suggestions: ["补充评价量表与达标标准"]
      }
    ],
    revisionCount: 1,
    stoppedBy: "quality_met",
    trace: [
      { node: "retrieve", ok: true, latencyMs: 2, detail: "hits=2" },
      { node: "draft", ok: true, latencyMs: 1200, detail: "source=llm sections=6" },
      { node: "critic", ok: true, latencyMs: 800, detail: "overall=70 source=llm issues=1" },
      { node: "revise", ok: true, latencyMs: 900, detail: "round=1 changed=true" },
      { node: "critic", ok: true, latencyMs: 700, detail: "overall=88 source=llm issues=0" },
      { node: "finalize", ok: true, latencyMs: 0, detail: "" }
    ],
    provider: "ollama",
    model: "qwen2.5:7b",
    latencyMs: 3650,
    ...overrides
  };
}

test("python lesson response maps to node lesson plan draft", () => {
  const { draft, meta } = mapPythonLessonResponse(pythonResponse(), INPUT);
  assert.equal(draft.title, "修订版：分数的意义 教学设计");
  assert.equal(draft.sections.length, 4);
  assert.deepEqual(draft.sections[0].bullets, ["理解单位“1”", "能举例说明分数"]);
  assert.equal(draft.sections[1].body, "学生对单位“1”理解不稳固。");
  assert.equal(draft.input.topic, "分数的意义");
  assert.match(draft.sourceNote, /修订 1 轮/);
  assert.match(draft.sourceNote, /quality_met/);
  assert.match(draft.sourceNote, /88 分/);
  assert.equal(meta.revisionCount, 1);
  assert.equal(meta.overallScore, 88);
  assert.equal(meta.stoppedBy, "quality_met");
  assert.equal(meta.provider, "ollama");
  assert.equal(meta.trace.length, 6);
  assert.ok(meta.review);
  assert.equal(meta.review.initialScore, 70);
  assert.equal(meta.review.finalScore, 88);
  assert.equal(meta.review.revisionCount, 1);
  assert.equal(meta.review.stoppedBy, "quality_met");
  assert.deepEqual(meta.review.issues, ["评价设计缺少可观测的量规"]);
  assert.deepEqual(meta.review.suggestions, ["补充评价量表与达标标准"]);
  assert.equal(meta.review.rounds.length, 2);
  assert.equal(meta.review.rounds[0].score, 70);
  assert.deepEqual(meta.review.rounds[0].issues, ["教学过程时间分配不清晰"]);
});

test("incomplete python draft is rejected so caller can fall back", () => {
  assert.throws(
    () =>
      mapPythonLessonResponse(
        pythonResponse({
          draft: { title: "空教案", sections: [{ heading: "教学目标", bullets: ["只有一条"] }] }
        }),
        INPUT
      ),
    /章节不完整/
  );
  assert.throws(() => mapPythonLessonResponse({}, INPUT), /章节不完整/);
});

test("runPythonLessonWorkflow sends lesson input and parses response", async () => {
  const received: Array<Record<string, unknown>> = [];
  const server = createServer(async (request: IncomingMessage, response: ServerResponse) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    received.push({
      url: request.url,
      body: JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>
    });
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify(pythonResponse()));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  const previousUrl = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_SERVICE_URL = `http://127.0.0.1:${address.port}`;
  try {
    const { draft, meta } = await runPythonLessonWorkflow(INPUT);
    assert.equal(received[0].url, "/agent/lesson/draft");
    const body = received[0].body as {
      input: Record<string, unknown>;
      maxRevisions: number;
      qualityThreshold: number;
    };
    assert.equal(body.input.topic, "分数的意义");
    assert.deepEqual(body.input.knowledgeBaseIds, ["kb_1"]);
    assert.equal(body.maxRevisions, 1);
    assert.equal(body.qualityThreshold, 80);
    assert.equal(draft.sections.length, 4);
    assert.equal(meta.revisionCount, 1);
  } finally {
    if (previousUrl === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previousUrl;
    }
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

const CURRENT_DRAFT = {
  title: "旧版：分数的意义 教学设计",
  input: INPUT,
  sections: [
    { heading: "教学目标", bullets: ["理解单位“1”"] },
    { heading: "学情分析", body: "学生对单位“1”理解不稳固。" },
    { heading: "教学过程", bullets: ["导入 5 分钟"] }
  ],
  sourceNote: "旧版说明",
  version: 1,
  createdAt: "2026-12-17T00:00:00.000Z"
} satisfies LessonPlanDraft;

test("refine mode sends currentDraft and uses refine wording", async () => {
  const received: Array<Record<string, unknown>> = [];
  const server = createServer(async (request: IncomingMessage, response: ServerResponse) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    received.push(JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>);
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify(pythonResponse()));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  const previousUrl = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_SERVICE_URL = `http://127.0.0.1:${address.port}`;
  try {
    const { draft } = await runPythonLessonWorkflow(INPUT, {
      mode: "refine",
      currentDraft: CURRENT_DRAFT
    });
    const body = received[0] as {
      mode: string;
      currentDraft: { title: string; sections: unknown[] };
    };
    assert.equal(body.mode, "refine");
    assert.equal(body.currentDraft.title, "旧版：分数的意义 教学设计");
    assert.equal(body.currentDraft.sections.length, 3);
    assert.match(draft.sourceNote, /反思闭环：修订 1 轮/);
    const refined = mapPythonLessonResponse(
      { ...pythonResponse(), draft: { ...pythonResponse().draft, sourceNote: "" } },
      INPUT,
      "refine"
    );
    assert.match(refined.draft.sourceNote, /优化/);
  } finally {
    if (previousUrl === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previousUrl;
    }
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("streamPythonLessonWorkflow parses step events and final result", async () => {
  const received: Array<Record<string, unknown>> = [];
  const server = createServer(async (request: IncomingMessage, response: ServerResponse) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    received.push({
      url: request.url,
      body: JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>
    });
    response.writeHead(200, { "content-type": "text/event-stream; charset=utf-8" });
    const step = (payload: Record<string, unknown>) =>
      `event: step\ndata: ${JSON.stringify(payload)}\n\n`;
    response.write(step({ node: "retrieve", hits: 2 }));
    response.write(step({ node: "critic", round: 1, score: 70, issues: 1 }));
    response.write(step({ node: "finalize", score: 88, revisionCount: 1, stoppedBy: "quality_met" }));
    response.write(`event: done\ndata: ${JSON.stringify(pythonResponse())}\n\n`);
    response.end();
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  const previousUrl = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_SERVICE_URL = `http://127.0.0.1:${address.port}`;
  try {
    const steps: PythonLessonStepEvent[] = [];
    const { draft, meta } = await streamPythonLessonWorkflow(
      INPUT,
      { mode: "generate" },
      { onStep: (step) => steps.push(step) }
    );
    assert.equal(received[0].url, "/agent/lesson/draft/stream");
    assert.equal((received[0].body as { mode: string }).mode, "generate");
    assert.deepEqual(
      steps.map((step) => step.node),
      ["retrieve", "critic", "finalize"]
    );
    assert.equal(steps[1].score, 70);
    assert.equal(steps[1].issues, 1);
    assert.equal(draft.sections.length, 4);
    assert.equal(meta.revisionCount, 1);
  } finally {
    if (previousUrl === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previousUrl;
    }
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("streamPythonLessonWorkflow surfaces error events", async () => {
  const server = createServer((_request: IncomingMessage, response: ServerResponse) => {
    response.writeHead(200, { "content-type": "text/event-stream; charset=utf-8" });
    response.write(`event: error\ndata: ${JSON.stringify({ message: "模型暂不可用" })}\n\n`);
    response.end();
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  const previousUrl = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_SERVICE_URL = `http://127.0.0.1:${address.port}`;
  try {
    await assert.rejects(
      () => streamPythonLessonWorkflow(INPUT, { mode: "generate" }),
      /模型暂不可用/
    );
  } finally {
    if (previousUrl === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previousUrl;
    }
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("external mcp knowledge maps to deduped external citations", () => {
  const { meta } = mapPythonLessonResponse(
    pythonResponse({
      knowledge: [
        { documentName: "课标.md", snippet: "课标片段", source: "rag" },
        {
          documentName: "示例教研资料.md",
          headingPath: "分数的意义",
          snippet: "用苹果平均分引出单位 1",
          score: 0.9,
          source: "mcp",
          server: "filesystem"
        },
        {
          documentName: "示例教研资料.md",
          headingPath: "分数的意义",
          snippet: "重复片段",
          score: 0.8,
          source: "mcp",
          server: "filesystem"
        }
      ]
    }),
    INPUT
  );
  assert.ok(meta.externalCitations);
  assert.equal(meta.externalCitations.length, 1);
  assert.equal(meta.externalCitations[0].documentName, "示例教研资料.md");
  assert.equal(meta.externalCitations[0].headingPath, "分数的意义");
  assert.equal(meta.externalCitations[0].snippet, "用苹果平均分引出单位 1");
  assert.equal(meta.externalCitations[0].score, 0.9);
  assert.equal(meta.externalCitations[0].server, "filesystem");

  const plain = mapPythonLessonResponse(pythonResponse(), INPUT);
  assert.deepEqual(plain.meta.externalCitations, []);
});
