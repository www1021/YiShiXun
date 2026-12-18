import assert from "node:assert/strict";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import test from "node:test";
import {
  buildLessonReviewMessage,
  extractLessonReview,
  fetchAgentCard,
  sendA2aLessonReview,
  type A2aTask
} from "./a2aClient.js";

const CARD = {
  protocolVersion: "0.3.0",
  name: "YiShiXun 教研评审 Agent",
  url: "http://127.0.0.1:8790/a2a",
  preferredTransport: "JSONRPC",
  capabilities: { stateTransitionHistory: true },
  skills: [{ id: "lesson_review", name: "教学设计评审" }]
};

function makeTask(overrides: Record<string, unknown> = {}): A2aTask {
  return {
    id: "task-abc",
    contextId: "ctx-1",
    kind: "task",
    status: { state: "completed" },
    history: [],
    artifacts: [
      {
        artifactId: "artifact-1",
        name: "教研评审报告",
        parts: [
          {
            kind: "data",
            data: {
              overallScore: 86,
              source: "llm",
              dimensions: [{ name: "目标对齐", score: 88, comment: "目标可测" }],
              issues: ["练习缺少分层"],
              suggestions: ["增加分层练习"]
            }
          },
          { kind: "text", text: "# 教研评审报告：分数的意义" }
        ]
      }
    ],
    metadata: {
      skill: "lesson_review",
      source: "llm",
      overallScore: 86,
      provider: "ollama",
      model: "qwen2.5:7b",
      stateTransitions: [{ state: "submitted" }, { state: "working" }, { state: "completed" }],
      trace: [
        { node: "a2a.receive", ok: true, latencyMs: 0, detail: "message/send skill=lesson_review" },
        { node: "critic", ok: true, latencyMs: 1234, detail: "overall=86 source=llm issues=1" }
      ]
    },
    ...overrides
  };
}

async function withServer(
  handler: (req: IncomingMessage, res: ServerResponse, body: string) => void,
  run: (baseUrl: string) => Promise<void>
) {
  const server = createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk.toString();
    });
    req.on("end", () => handler(req, res, body));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  const previous = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_SERVICE_URL = `http://127.0.0.1:${port}`;
  try {
    await run(`http://127.0.0.1:${port}`);
  } finally {
    if (previous === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previous;
    }
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

test("buildLessonReviewMessage 构造 A2A data part 消息", () => {
  const message = buildLessonReviewMessage({
    draft: { title: "分数的意义", sections: [] },
    lessonInput: { subject: "数学" }
  });
  assert.equal(message.role, "user");
  assert.match(message.messageId ?? "", /^msg-/);
  assert.equal(message.parts.length, 1);
  assert.equal(message.parts[0].kind, "data");
  const data = message.parts[0].data as Record<string, unknown>;
  assert.equal(data.skill, "lesson_review");
  assert.deepEqual(data.lessonInput, { subject: "数学" });
});

test("extractLessonReview 解析 Artifact 的 data / text part 与 metadata", () => {
  const review = extractLessonReview(makeTask());
  assert.equal(review.overallScore, 86);
  assert.equal(review.source, "llm");
  assert.equal(review.provider, "ollama");
  assert.equal(review.model, "qwen2.5:7b");
  assert.equal(review.critique?.overallScore, 86);
  assert.match(review.reportText, /教研评审报告/);
  assert.deepEqual(
    review.trace.map((step) => step.node),
    ["a2a.receive", "critic"]
  );
});

test("extractLessonReview 兼容缺失 artifacts / metadata 的任务", () => {
  const review = extractLessonReview({ id: "task-empty", kind: "task", status: { state: "failed" } });
  assert.equal(review.overallScore, null);
  assert.equal(review.source, null);
  assert.equal(review.critique, null);
  assert.equal(review.reportText, "");
  assert.deepEqual(review.trace, []);
});

test("fetchAgentCard 与 sendA2aLessonReview 走真实 HTTP（Agent Card + JSON-RPC）", async () => {
  let rpcRequest: Record<string, unknown> | undefined;
  await withServer(
    (req, res, body) => {
      res.setHeader("content-type", "application/json");
      if (req.url === "/.well-known/agent-card.json") {
        res.end(JSON.stringify(CARD));
        return;
      }
      if (req.url === "/a2a" && req.method === "POST") {
        rpcRequest = JSON.parse(body) as Record<string, unknown>;
        res.end(JSON.stringify({ jsonrpc: "2.0", id: rpcRequest.id, result: makeTask() }));
        return;
      }
      res.statusCode = 404;
      res.end(JSON.stringify({ detail: "not found" }));
    },
    async () => {
      const { card } = await fetchAgentCard();
      assert.equal(card.name, CARD.name);
      assert.equal(card.skills?.[0]?.id, "lesson_review");

      const { task, rpcId } = await sendA2aLessonReview({
        draft: { title: "分数的意义", sections: [{ heading: "教学目标", bullets: ["理解单位1"] }] },
        lessonInput: { subject: "数学", topic: "分数的意义" }
      });
      assert.equal(task.id, "task-abc");
      assert.equal(rpcRequest?.method, "message/send");
      assert.equal(rpcRequest?.jsonrpc, "2.0");
      assert.equal(rpcRequest?.id, rpcId);
      const params = rpcRequest?.params as Record<string, unknown>;
      const message = params.message as Record<string, unknown>;
      const parts = message.parts as Array<Record<string, unknown>>;
      assert.equal(parts[0].kind, "data");
      assert.equal((params.configuration as Record<string, unknown>).blocking, true);
      const review = extractLessonReview(task);
      assert.equal(review.overallScore, 86);
    }
  );
});

test("A2A JSON-RPC 错误与缺失 result 会抛出可读错误", async () => {
  await withServer(
    (req, res, body) => {
      res.setHeader("content-type", "application/json");
      if (req.url === "/a2a") {
        const request = JSON.parse(body) as { id?: string };
        res.end(
          JSON.stringify({
            jsonrpc: "2.0",
            id: request.id,
            error: { code: -32602, message: "Invalid params: message.parts 不能为空" }
          })
        );
        return;
      }
      res.end(JSON.stringify(CARD));
    },
    async () => {
      await assert.rejects(
        () => sendA2aLessonReview({ draft: { title: "x", sections: [] } }),
        /A2A JSON-RPC 错误 -32602: Invalid params/
      );
    }
  );

  await withServer(
    (_req, res) => {
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify({ jsonrpc: "2.0", id: "req-1" }));
    },
    async () => {
      await assert.rejects(() => fetchAgentCard(), /A2A Agent Card 格式不正确/);
    }
  );
});
