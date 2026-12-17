import assert from "node:assert/strict";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { randomUUID } from "node:crypto";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { clearRegisteredProviders, registerProvider } from "../ai/gateway.js";
import { closeUsageStoreForTests } from "../ai/usageStore.js";
import { closeAgentRunStoreForTests, listAgentRuns } from "../ai/agentRunStore.js";
import { createClassroomState } from "./classroomGenerator.js";
import { analyzeTeacherAction } from "./teacherActionAnalyzer.js";
import { planClassroomTurnWithAgent } from "./classroomOrchestratorAgent.js";

function resetEnv() {
  process.env.LLM_USAGE_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-orchestrator-usage-${randomUUID()}.db`
  );
  process.env.AGENT_RUNS_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-orchestrator-runs-${randomUUID()}.db`
  );
  process.env.LLM_RETRY_BASE_MS = "1";
  process.env.LLM_RETRY_JITTER_MS = "0";
  process.env.LLM_RETRY_MAX_DELAY_MS = "5";
  process.env.LLM_FALLBACK_ORDER = "";
  delete process.env.QWEN_API_KEY;
  delete process.env.DASHSCOPE_API_KEY;
  delete process.env.AI_API_KEY;
  delete process.env.MINIMAX_API_KEY;
  delete process.env.MIMO_ANTHROPIC_API_KEY;
  delete process.env.OLLAMA_BASE_URL;
  clearRegisteredProviders();
  closeUsageStoreForTests();
  closeAgentRunStoreForTests();
}

async function startMockServer(handler: (body: Record<string, unknown>, index: number) => unknown) {
  let calls = 0;
  const bodies: Array<Record<string, unknown>> = [];
  const server = createServer(async (request: IncomingMessage, response: ServerResponse) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    const body = JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>;
    bodies.push(body);
    const payload = handler(body, calls);
    calls += 1;
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify(payload));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") {
    throw new Error("mock server address unavailable");
  }
  return {
    url: `http://127.0.0.1:${address.port}`,
    bodies,
    calls: () => calls,
    close: () => new Promise<void>((resolve) => server.close(() => resolve()))
  };
}

function registerMockProvider(url: string) {
  registerProvider({
    id: "qwen",
    protocol: "openai",
    baseUrl: url,
    apiKey: "test-key",
    model: "orchestrator-model",
    path: "/v1/chat/completions"
  });
}

function toolCallResponse(
  calls: Array<{ id: string; name: string; arguments: Record<string, unknown> }>
) {
  return {
    choices: [
      {
        message: {
          content: "",
          tool_calls: calls.map((call) => ({
            id: call.id,
            type: "function",
            function: { name: call.name, arguments: JSON.stringify(call.arguments) }
          }))
        }
      }
    ],
    usage: { prompt_tokens: 40, completion_tokens: 12, total_tokens: 52 }
  };
}

function textResponse(text: string) {
  return {
    choices: [{ message: { content: text } }],
    usage: { prompt_tokens: 30, completion_tokens: 8, total_tokens: 38 }
  };
}

test("planClassroomTurnWithAgent picks responders, triggers event and adds observer tip via tools", async () => {
  resetEnv();
  const state = createClassroomState({
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义",
    classType: "普通班",
    trainingGoal: "提问训练",
    difficulty: "普通"
  });
  const first = state.students[0]!;
  const second = state.students[1]!;
  const teacherText = "同学们想一想，为什么分母表示平均分成的份数？";
  const action = analyzeTeacherAction(teacherText, state);

  const mock = await startMockServer((_body, index) =>
    index === 0
      ? toolCallResponse([
          {
            id: "call_responders",
            name: "select_responders",
            arguments: { studentIds: [first.id, second.id], reason: "覆盖不同层次学生" }
          },
          {
            id: "call_event",
            name: "trigger_classroom_event",
            arguments: {
              type: "no_response",
              description: "提问后只有少数学生准备回应，参与度偏低。"
            }
          },
          {
            id: "call_tip",
            name: "add_observer_tip",
            arguments: { tip: "问题较抽象，可先让学生用折纸表示分母。" }
          }
        ])
      : textResponse("本轮安排两名学生回答，并提示教师补充直观操作。")
  );

  try {
    registerMockProvider(mock.url);
    const plan = await planClassroomTurnWithAgent({
      state,
      teacherText,
      action,
      maxSteps: 4
    });

    assert.ok(plan);
    assert.deepEqual(plan?.responderIds, [first.id, second.id]);
    assert.deepEqual(
      plan?.events.map((event) => event.type),
      ["no_response"]
    );
    assert.equal(plan?.observerTips.length, 1);
    assert.match(plan?.observerTips[0] || "", /折纸/);
    assert.equal(plan?.stoppedBy, "final_answer");
    assert.equal(plan?.toolCallCount, 3);
    assert.equal(
      plan?.trace.filter((step) => step.type === "tool" && step.ok).length,
      3
    );

    const firstBody = mock.bodies[0] as {
      tools?: Array<{ function?: { name?: string } }>;
    };
    assert.deepEqual(
      firstBody.tools?.map((tool) => tool.function?.name),
      ["select_responders", "trigger_classroom_event", "add_observer_tip"]
    );

    const runs = listAgentRuns({ task: "classroom.orchestrator" });
    assert.equal(runs.length, 1);
    assert.equal(runs[0]?.ok, true);
    assert.equal(runs[0]?.toolCallCount, 3);
    assert.equal(runs[0]?.trace.length, 5);
    assert.equal(runs[0]?.provider, "qwen");
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("planClassroomTurnWithAgent rejects unknown student ids and lets the agent correct itself", async () => {
  resetEnv();
  const state = createClassroomState({ topic: "分数的意义" });
  const validStudent = state.students[0]!;
  const action = analyzeTeacherAction("谁来回答这个问题？", state);

  const mock = await startMockServer((_body, index) => {
    if (index === 0) {
      return toolCallResponse([
        {
          id: "bad_pick",
          name: "select_responders",
          arguments: { studentIds: ["ghost-student"] }
        }
      ]);
    }
    if (index === 1) {
      return toolCallResponse([
        {
          id: "fixed_pick",
          name: "select_responders",
          arguments: { studentIds: [validStudent.id] }
        }
      ]);
    }
    return textResponse("已改为点名名单内学生。");
  });

  try {
    registerMockProvider(mock.url);
    const plan = await planClassroomTurnWithAgent({
      state,
      teacherText: "谁来回答这个问题？",
      action,
      maxSteps: 4
    });

    assert.ok(plan);
    assert.deepEqual(plan?.responderIds, [validStudent.id]);
    const toolSteps = plan?.trace.filter((step) => step.type === "tool") || [];
    assert.equal(toolSteps[0]?.ok, false);
    assert.match(toolSteps[0]?.error || "", /未知学生 ID/);
    assert.equal(toolSteps[1]?.ok, true);
    const secondBody = mock.bodies[1] as {
      messages: Array<{ role: string; content?: string }>;
    };
    const errorMessage = secondBody.messages.find((message) => message.role === "tool");
    assert.match(errorMessage?.content || "", /未知学生 ID/);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});
