import assert from "node:assert/strict";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { randomUUID } from "node:crypto";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  chatCompletion,
  clearRegisteredProviders,
  LlmGatewayError,
  registerProvider,
  streamChatCompletion
} from "./gateway.js";
import { closeUsageStoreForTests, getLlmUsageSummary } from "./usageStore.js";

type MockHandler = (
  request: IncomingMessage,
  response: ServerResponse,
  body: string
) => void | Promise<void>;

async function startMockServer(handler: MockHandler) {
  const server = createServer(async (request, response) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    await handler(request, response, Buffer.concat(chunks).toString("utf8"));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") {
    throw new Error("mock server address unavailable");
  }
  return {
    url: `http://127.0.0.1:${address.port}`,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
      })
  };
}

function resetEnv() {
  process.env.LLM_USAGE_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-llm-usage-${randomUUID()}.db`
  );
  process.env.LLM_RETRY_BASE_MS = "1";
  process.env.LLM_RETRY_JITTER_MS = "0";
  process.env.LLM_RETRY_MAX_DELAY_MS = "5";
  process.env.LLM_FALLBACK_ORDER = "";
  process.env.LLM_DEFAULT_PROVIDER = "qwen";
  delete process.env.QWEN_API_KEY;
  delete process.env.DASHSCOPE_API_KEY;
  delete process.env.AI_API_KEY;
  delete process.env.MINIMAX_API_KEY;
  delete process.env.MIMO_ANTHROPIC_API_KEY;
  delete process.env.OLLAMA_BASE_URL;
  clearRegisteredProviders();
  closeUsageStoreForTests();
}

function registerOpenAiProvider(id: string, baseUrl: string, overrides: Record<string, unknown> = {}) {
  registerProvider({
    id,
    protocol: "openai",
    baseUrl,
    apiKey: "test-key",
    model: `${id}-model`,
    path: "/v1/chat/completions",
    ...overrides
  });
}

function registerAnthropicProvider(id: string, baseUrl: string) {
  registerProvider({
    id,
    protocol: "anthropic",
    baseUrl,
    apiKey: "test-key",
    model: `${id}-model`,
    path: "/v1/messages"
  });
}

test("openai-compatible non-stream chat parses text, usage and records metrics", async () => {
  resetEnv();
  let capturedBody: Record<string, unknown> | undefined;
  let capturedAuth = "";
  const mock = await startMockServer((request, response, body) => {
    capturedAuth = String(request.headers.authorization || "");
    capturedBody = JSON.parse(body) as Record<string, unknown>;
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        choices: [{ message: { content: "你好，这是网关测试。" } }],
        usage: { prompt_tokens: 11, completion_tokens: 7, total_tokens: 18 }
      })
    );
  });

  try {
    registerOpenAiProvider("test-openai", mock.url);
    const result = await chatCompletion({
      provider: "test-openai",
      fallbacks: [],
      task: "unit.openai",
      system: "你是测试助手",
      messages: [{ role: "user", content: "你好" }],
      maxTokens: 64,
      temperature: 0.2
    });

    assert.equal(result.text, "你好，这是网关测试。");
    assert.equal(result.provider, "test-openai");
    assert.equal(result.fallbackUsed, false);
    assert.equal(result.usage.totalTokens, 18);
    assert.equal(result.usage.estimated, false);
    assert.equal(capturedAuth, "Bearer test-key");
    assert.equal(capturedBody?.model, "test-openai-model");
    assert.equal((capturedBody?.messages as Array<{ role: string }>)[0]?.role, "system");

    const summary = getLlmUsageSummary();
    assert.equal(summary.totals.calls, 1);
    assert.equal(summary.totals.succeeded, 1);
    assert.equal(summary.totals.totalTokens, 18);
    assert.equal(summary.byProvider[0]?.provider, "test-openai");
    assert.equal(summary.byTask[0]?.task, "unit.openai");
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("openai-compatible streaming emits deltas and reasoning deltas", async () => {
  resetEnv();
  const mock = await startMockServer((_request, response) => {
    response.writeHead(200, { "content-type": "text/event-stream" });
    response.write(
      `data: ${JSON.stringify({ choices: [{ delta: { reasoning_content: "思考中" } }] })}\n\n`
    );
    response.write(
      `data: ${JSON.stringify({ choices: [{ delta: { content: "流式" } }] })}\n\n`
    );
    response.write(
      `data: ${JSON.stringify({
        choices: [{ delta: { content: "回答" } }],
        usage: { prompt_tokens: 4, completion_tokens: 2, total_tokens: 6 }
      })}\n\n`
    );
    response.write("data: [DONE]\n\n");
    response.end();
  });

  try {
    registerOpenAiProvider("test-stream", mock.url);
    const deltas: string[] = [];
    const thinking: string[] = [];
    const result = await streamChatCompletion({
      provider: "test-stream",
      fallbacks: [],
      task: "unit.stream",
      messages: [{ role: "user", content: "hi" }],
      maxTokens: 32,
      onDelta: (delta) => deltas.push(delta),
      onThinkingDelta: (delta) => thinking.push(delta)
    });

    assert.equal(result.text, "流式回答");
    assert.equal(result.reasoning, "思考中");
    assert.deepEqual(deltas, ["流式", "回答"]);
    assert.deepEqual(thinking, ["思考中"]);
    assert.equal(result.usage.totalTokens, 6);
    assert.equal(result.usage.estimated, false);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("anthropic provider supports both non-stream and streaming protocols", async () => {
  resetEnv();
  let hitCount = 0;
  const mock = await startMockServer((request, response, body) => {
    hitCount += 1;
    assert.equal(request.headers["x-api-key"], "test-key");
    const payload = JSON.parse(body) as { stream?: boolean };
    if (!payload.stream) {
      response.writeHead(200, { "content-type": "application/json" });
      response.end(
        JSON.stringify({
          content: [{ type: "text", text: "Anthropic 非流式回答" }],
          usage: { input_tokens: 9, output_tokens: 4 }
        })
      );
      return;
    }

    response.writeHead(200, { "content-type": "text/event-stream" });
    response.write(
      `event: message_start\ndata: ${JSON.stringify({
        type: "message_start",
        message: { usage: { input_tokens: 6, output_tokens: 0 } }
      })}\n\n`
    );
    response.write(
      `event: content_block_delta\ndata: ${JSON.stringify({
        type: "content_block_delta",
        delta: { type: "text_delta", text: "Anthropic " }
      })}\n\n`
    );
    response.write(
      `event: content_block_delta\ndata: ${JSON.stringify({
        type: "content_block_delta",
        delta: { type: "text_delta", text: "流式回答" }
      })}\n\n`
    );
    response.write(
      `event: message_delta\ndata: ${JSON.stringify({
        type: "message_delta",
        delta: { stop_reason: "end_turn" },
        usage: { output_tokens: 5 }
      })}\n\n`
    );
    response.write("event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n");
    response.end();
  });

  try {
    registerAnthropicProvider("test-anthropic", mock.url);
    const complete = await chatCompletion({
      provider: "test-anthropic",
      fallbacks: [],
      task: "unit.anthropic",
      messages: [{ role: "user", content: "hi" }],
      maxTokens: 64
    });
    assert.equal(complete.text, "Anthropic 非流式回答");
    assert.equal(complete.usage.promptTokens, 9);
    assert.equal(complete.usage.completionTokens, 4);

    const deltas: string[] = [];
    const streamed = await streamChatCompletion({
      provider: "test-anthropic",
      fallbacks: [],
      task: "unit.anthropic.stream",
      messages: [{ role: "user", content: "hi" }],
      maxTokens: 64,
      onDelta: (delta) => deltas.push(delta)
    });
    assert.equal(streamed.text, "Anthropic 流式回答");
    assert.deepEqual(deltas, ["Anthropic ", "流式回答"]);
    assert.equal(streamed.usage.promptTokens, 6);
    assert.equal(streamed.usage.completionTokens, 5);
    assert.equal(hitCount, 2);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("gateway retries retryable 5xx errors with exponential backoff", async () => {
  resetEnv();
  let hits = 0;
  const mock = await startMockServer((_request, response) => {
    hits += 1;
    if (hits < 3) {
      response.writeHead(503, { "content-type": "application/json" });
      response.end(JSON.stringify({ error: { message: "temporarily unavailable" } }));
      return;
    }
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        choices: [{ message: { content: "retry-ok" } }],
        usage: { prompt_tokens: 2, completion_tokens: 3, total_tokens: 5 }
      })
    );
  });

  try {
    registerOpenAiProvider("test-retry", mock.url);
    const result = await chatCompletion({
      provider: "test-retry",
      fallbacks: [],
      task: "unit.retry",
      messages: [{ role: "user", content: "hi" }],
      maxRetries: 2
    });

    assert.equal(result.text, "retry-ok");
    assert.equal(hits, 3);
    assert.equal(result.attempts.length, 1);
    assert.equal(result.attempts[0]?.httpAttempts, 3);
    assert.equal(getLlmUsageSummary().totals.calls, 1);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("gateway does not retry client auth errors (401)", async () => {
  resetEnv();
  let hits = 0;
  const mock = await startMockServer((_request, response) => {
    hits += 1;
    response.writeHead(401, { "content-type": "application/json" });
    response.end(JSON.stringify({ error: { message: "invalid api key" } }));
  });

  try {
    registerOpenAiProvider("test-401", mock.url);
    await assert.rejects(
      () =>
        chatCompletion({
          provider: "test-401",
          fallbacks: [],
          task: "unit.401",
          messages: [{ role: "user", content: "hi" }],
          maxRetries: 3
        }),
      (error: unknown) => {
        assert.ok(error instanceof LlmGatewayError);
        assert.equal(error.status, 401);
        assert.equal(error.kind, "http");
        assert.equal(error.attempts.length, 1);
        assert.equal(error.attempts[0]?.httpAttempts, 1);
        return true;
      }
    );
    assert.equal(hits, 1);

    const summary = getLlmUsageSummary();
    assert.equal(summary.totals.calls, 1);
    assert.equal(summary.totals.failed, 1);
    assert.equal(summary.recentErrors[0]?.statusCode, 401);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("gateway falls back to the next provider when the primary fails", async () => {
  resetEnv();
  let primaryHits = 0;
  let fallbackHits = 0;
  const primary = await startMockServer((_request, response) => {
    primaryHits += 1;
    response.writeHead(500, { "content-type": "application/json" });
    response.end(JSON.stringify({ error: { message: "primary down" } }));
  });
  const fallback = await startMockServer((_request, response) => {
    fallbackHits += 1;
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        choices: [{ message: { content: "fallback-answer" } }],
        usage: { prompt_tokens: 3, completion_tokens: 4, total_tokens: 7 }
      })
    );
  });

  try {
    registerOpenAiProvider("test-primary", primary.url);
    registerOpenAiProvider("test-fallback", fallback.url);
    const result = await chatCompletion({
      provider: "test-primary",
      fallbacks: ["test-fallback"],
      task: "unit.fallback",
      messages: [{ role: "user", content: "hi" }],
      maxRetries: 1
    });

    assert.equal(result.text, "fallback-answer");
    assert.equal(result.provider, "test-fallback");
    assert.equal(result.fallbackUsed, true);
    assert.equal(primaryHits, 2);
    assert.equal(fallbackHits, 1);
    assert.equal(result.attempts.length, 2);
    assert.equal(result.attempts[0]?.ok, false);
    assert.equal(result.attempts[0]?.httpAttempts, 2);
    assert.equal(result.attempts[1]?.ok, true);

    const summary = getLlmUsageSummary();
    assert.equal(summary.totals.calls, 1);
    assert.equal(summary.totals.fallbackCalls, 1);
    assert.equal(summary.byProvider.find((item) => item.provider === "test-fallback")?.calls, 1);
  } finally {
    await primary.close();
    await fallback.close();
    clearRegisteredProviders();
  }
});

test("gateway times out slow provider and falls back", async () => {
  resetEnv();
  const slow = await startMockServer(async (_request, response) => {
    await new Promise((resolve) => setTimeout(resolve, 400));
    if (!response.writableEnded) {
      response.writeHead(200, { "content-type": "application/json" });
      response.end(JSON.stringify({ choices: [{ message: { content: "too-late" } }] }));
    }
  });
  const fast = await startMockServer((_request, response) => {
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        choices: [{ message: { content: "fast-answer" } }],
        usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 }
      })
    );
  });

  try {
    registerOpenAiProvider("test-slow", slow.url);
    registerOpenAiProvider("test-fast", fast.url);
    const result = await chatCompletion({
      provider: "test-slow",
      fallbacks: ["test-fast"],
      task: "unit.timeout",
      messages: [{ role: "user", content: "hi" }],
      timeoutMs: 60,
      maxRetries: 0
    });

    assert.equal(result.text, "fast-answer");
    assert.equal(result.provider, "test-fast");
    assert.equal(result.attempts[0]?.ok, false);
    assert.equal(result.attempts[0]?.errorType, "timeout");
  } finally {
    await slow.close();
    await fast.close();
    clearRegisteredProviders();
  }
});

test("no configured provider throws a clear LlmGatewayError", async () => {
  resetEnv();
  await assert.rejects(
    () =>
      chatCompletion({
        provider: "definitely-missing",
        fallbacks: [],
        messages: [{ role: "user", content: "hi" }]
      }),
    (error: unknown) => {
      assert.ok(error instanceof LlmGatewayError);
      assert.equal(error.kind, "no_provider");
      return true;
    }
  );
});
