import assert from "node:assert/strict";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { randomUUID } from "node:crypto";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { clearRegisteredProviders, registerProvider } from "./gateway.js";
import { closeUsageStoreForTests } from "./usageStore.js";
import { closeAgentRunStoreForTests } from "./agentRunStore.js";
import {
  parseToolArguments,
  runToolAgent,
  validateToolArguments,
  type AgentTool
} from "./toolLoop.js";

function resetEnv() {
  process.env.LLM_USAGE_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-tool-usage-${randomUUID()}.db`
  );
  process.env.AGENT_RUNS_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-tool-runs-${randomUUID()}.db`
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

async function startMockServer(
  handler: (body: Record<string, unknown>, index: number) => unknown
) {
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

function openAiToolCallResponse(calls: Array<{ id: string; name: string; arguments: string }>) {
  return {
    choices: [
      {
        message: {
          content: "",
          tool_calls: calls.map((call) => ({
            id: call.id,
            type: "function",
            function: { name: call.name, arguments: call.arguments }
          }))
        }
      }
    ],
    usage: { prompt_tokens: 30, completion_tokens: 10, total_tokens: 40 }
  };
}

function openAiTextResponse(text: string) {
  return {
    choices: [{ message: { content: text } }],
    usage: { prompt_tokens: 20, completion_tokens: 5, total_tokens: 25 }
  };
}

function registerOpenAi(url: string) {
  registerProvider({
    id: "tool-openai",
    protocol: "openai",
    baseUrl: url,
    apiKey: "test-key",
    model: "tool-model",
    path: "/v1/chat/completions"
  });
}

const studentToolSchema = {
  type: "object",
  properties: {
    studentIds: {
      type: "array",
      items: { type: "string" },
      minItems: 1,
      maxItems: 3
    },
    reason: { type: "string", maxLength: 120 }
  },
  required: ["studentIds"],
  additionalProperties: false
};

test("validateToolArguments checks required fields, types and enum deterministically", () => {
  assert.equal(validateToolArguments(studentToolSchema, { studentIds: ["s1"] }).ok, true);

  const missing = validateToolArguments(studentToolSchema, {});
  assert.equal(missing.ok, false);
  if (!missing.ok) {
    assert.match(missing.errors.join("；"), /studentIds 为必填/);
  }

  const wrongType = validateToolArguments(studentToolSchema, { studentIds: "s1" });
  assert.equal(wrongType.ok, false);
  if (!wrongType.ok) {
    assert.match(wrongType.errors.join("；"), /必须是数组/);
  }

  const tooMany = validateToolArguments(studentToolSchema, { studentIds: ["1", "2", "3", "4"] });
  assert.equal(tooMany.ok, false);

  const extra = validateToolArguments(studentToolSchema, { studentIds: ["s1"], extra: 1 });
  assert.equal(extra.ok, false);
  if (!extra.ok) {
    assert.match(extra.errors.join("；"), /不是允许的参数/);
  }

  const enumSchema = { type: "object", properties: { type: { type: "string", enum: ["a", "b"] } }, required: ["type"] };
  const badEnum = validateToolArguments(enumSchema, { type: "c" });
  assert.equal(badEnum.ok, false);

  const badJson = parseToolArguments("{not json");
  assert.equal(badJson.ok, false);
  assert.equal(parseToolArguments("").ok, true);
});

test("runToolAgent executes tool calls and returns the final answer (OpenAI protocol)", async () => {
  resetEnv();
  const executed: unknown[] = [];
  const mock = await startMockServer((_body, index) =>
    index === 0
      ? openAiToolCallResponse([
          {
            id: "call_1",
            name: "select_responders",
            arguments: JSON.stringify({ studentIds: ["s1", "s2"], reason: "覆盖不同层次" })
          }
        ])
      : openAiTextResponse("已选择两名学生回应。")
  );

  const tools: AgentTool[] = [
    {
      name: "select_responders",
      description: "选择应答学生",
      parameters: studentToolSchema,
      execute: (input) => {
        executed.push(input);
        return { selected: input.studentIds };
      }
    }
  ];

  try {
    registerOpenAi(mock.url);
    const result = await runToolAgent({
      task: "test.agent.loop",
      provider: "tool-openai",
      system: "你是测试调度智能体。",
      prompt: "请选择学生。",
      tools,
      maxSteps: 4
    });

    assert.equal(result.stoppedBy, "final_answer");
    assert.equal(result.finalText, "已选择两名学生回应。");
    assert.equal(result.toolCallCount, 1);
    assert.deepEqual(executed, [{ studentIds: ["s1", "s2"], reason: "覆盖不同层次" }]);
    assert.deepEqual(
      result.steps.map((step) => `${step.type}:${step.ok}`),
      ["llm:true", "tool:true", "llm:true"]
    );
    assert.equal(result.usage.totalTokens, 65);

    const firstBody = mock.bodies[0];
    assert.equal(Array.isArray(firstBody?.tools), true);
    const secondBody = mock.bodies[1] as {
      messages: Array<{ role: string; tool_call_id?: string; tool_calls?: unknown[] }>;
    };
    const assistantMessage = secondBody.messages.find((message) => message.role === "assistant");
    assert.equal(assistantMessage?.tool_calls?.length, 1);
    const toolMessage = secondBody.messages.find((message) => message.role === "tool");
    assert.equal(toolMessage?.tool_call_id, "call_1");
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("runToolAgent feeds schema errors back to the model without executing the tool", async () => {
  resetEnv();
  let executedCount = 0;
  const mock = await startMockServer((_body, index) =>
    index === 0
      ? openAiToolCallResponse([
          {
            id: "call_bad",
            name: "select_responders",
            arguments: JSON.stringify({ studentIds: "s1" })
          }
        ])
      : openAiTextResponse("参数修正后结束。")
  );

  const tools: AgentTool[] = [
    {
      name: "select_responders",
      description: "选择应答学生",
      parameters: studentToolSchema,
      execute: () => {
        executedCount += 1;
        return { ok: true };
      }
    }
  ];

  try {
    registerOpenAi(mock.url);
    const result = await runToolAgent({
      task: "test.agent.invalid_args",
      provider: "tool-openai",
      system: "测试",
      prompt: "选学生",
      tools,
      maxSteps: 3
    });

    assert.equal(executedCount, 0);
    assert.equal(result.steps[1]?.type, "tool");
    assert.equal(result.steps[1]?.ok, false);
    assert.match(result.steps[1]?.error || "", /参数校验失败/);
    const secondBody = mock.bodies[1] as {
      messages: Array<{ role: string; content?: string }>;
    };
    const toolMessage = secondBody.messages.find((message) => message.role === "tool");
    assert.match(toolMessage?.content || "", /参数校验失败/);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("runToolAgent reports unknown tools and thrown tool errors to the model", async () => {
  resetEnv();
  const mock = await startMockServer((_body, index) => {
    if (index === 0) {
      return openAiToolCallResponse([
        { id: "c1", name: "not_exist", arguments: "{}" },
        { id: "c2", name: "explode", arguments: "{}" }
      ]);
    }
    return openAiTextResponse("已根据错误信息处理。");
  });

  const tools: AgentTool[] = [
    {
      name: "explode",
      description: "总是抛错",
      parameters: { type: "object", properties: {} },
      execute: () => {
        throw new Error("工具内部故障");
      }
    }
  ];

  try {
    registerOpenAi(mock.url);
    const result = await runToolAgent({
      task: "test.agent.errors",
      provider: "tool-openai",
      system: "测试",
      prompt: "试错",
      tools,
      maxSteps: 3
    });

    const toolSteps = result.steps.filter((step) => step.type === "tool");
    assert.equal(toolSteps.length, 2);
    assert.match(toolSteps[0]?.error || "", /未知工具/);
    assert.match(toolSteps[1]?.error || "", /工具执行失败/);
    assert.equal(result.finalText, "已根据错误信息处理。");
    assert.equal(mock.calls(), 2);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("runToolAgent stops at maxSteps when the model keeps calling tools", async () => {
  resetEnv();
  const mock = await startMockServer(() =>
    openAiToolCallResponse([{ id: "loop", name: "ping", arguments: "{}" }])
  );
  const tools: AgentTool[] = [
    {
      name: "ping",
      description: "ping",
      parameters: { type: "object", properties: {} },
      execute: () => ({ pong: true })
    }
  ];

  try {
    registerOpenAi(mock.url);
    const result = await runToolAgent({
      task: "test.agent.max_steps",
      provider: "tool-openai",
      system: "测试",
      prompt: "一直调用",
      tools,
      maxSteps: 2
    });

    assert.equal(result.stoppedBy, "max_steps");
    assert.equal(result.toolCallCount, 2);
    assert.equal(mock.calls(), 2);
    assert.equal(result.steps.filter((step) => step.type === "llm").length, 2);
    assert.equal(result.steps.filter((step) => step.type === "tool").length, 2);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("Anthropic protocol maps tools to input_schema and tool_result back to user turn", async () => {
  resetEnv();
  const mock = await startMockServer((_body, index) =>
    index === 0
      ? {
          content: [
            { type: "tool_use", id: "toolu_1", name: "echo", input: { text: "hello" } }
          ],
          usage: { input_tokens: 18, output_tokens: 6 }
        }
      : {
          content: [{ type: "text", text: "回显完成。" }],
          usage: { input_tokens: 22, output_tokens: 4 }
        }
  );

  registerProvider({
    id: "tool-anthropic",
    protocol: "anthropic",
    baseUrl: mock.url,
    apiKey: "test-key",
    model: "claude-test",
    path: "/v1/messages"
  });

  const tools: AgentTool[] = [
    {
      name: "echo",
      description: "回显文本",
      parameters: {
        type: "object",
        properties: { text: { type: "string" } },
        required: ["text"]
      },
      execute: (input) => ({ echoed: input.text })
    }
  ];

  try {
    const result = await runToolAgent({
      task: "test.agent.anthropic",
      provider: "tool-anthropic",
      system: "测试",
      prompt: "调用 echo",
      tools,
      maxSteps: 3
    });

    assert.equal(result.finalText, "回显完成。");
    assert.equal(result.toolCallCount, 1);
    assert.equal(result.steps[1]?.ok, true);

    const firstBody = mock.bodies[0] as {
      tools?: Array<{ name: string; input_schema: unknown }>;
    };
    assert.equal(firstBody.tools?.[0]?.name, "echo");
    assert.deepEqual(firstBody.tools?.[0]?.input_schema, tools[0]?.parameters);

    const secondBody = mock.bodies[1] as {
      messages: Array<{ role: string; content: unknown }>;
    };
    const assistantTurn = secondBody.messages.find((message) => message.role === "assistant");
    const assistantBlocks = assistantTurn?.content as Array<{ type?: string; id?: string }>;
    assert.ok(assistantBlocks.some((block) => block.type === "tool_use" && block.id === "toolu_1"));

    const toolResultTurn = secondBody.messages[secondBody.messages.length - 1];
    assert.equal(toolResultTurn?.role, "user");
    const toolResultBlocks = toolResultTurn?.content as Array<{
      type?: string;
      tool_use_id?: string;
      content?: string;
    }>;
    assert.equal(toolResultBlocks[0]?.type, "tool_result");
    assert.equal(toolResultBlocks[0]?.tool_use_id, "toolu_1");
    assert.match(toolResultBlocks[0]?.content || "", /echoed/);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});
