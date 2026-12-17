import { LlmGatewayError, isRetryableStatus } from "./errors.js";
import type {
  ChatMessage,
  ImageContentBlock,
  ProviderConfig,
  TextContentBlock,
  TokenUsage,
  ToolCall,
  ToolDefinition
} from "./types.js";

export type ProviderCallRequest = {
  config: ProviderConfig;
  model: string;
  system?: string;
  messages: ChatMessage[];
  maxTokens: number;
  temperature?: number;
  enableThinking?: boolean;
  stream: boolean;
  signal: AbortSignal;
  extraBody?: Record<string, unknown>;
  /** 仅非流式模式支持工具调用；流式模式会忽略该字段 */
  tools?: ToolDefinition[];
  onDelta?: (text: string) => void;
  onThinkingDelta?: (text: string) => void;
};

export type ProviderCallResult = {
  text: string;
  reasoning: string;
  toolCalls?: ToolCall[];
  usage: TokenUsage;
};

export async function callProvider(request: ProviderCallRequest): Promise<ProviderCallResult> {
  if (request.config.protocol === "anthropic") {
    return callAnthropicProvider(request);
  }

  return callOpenAiCompatibleProvider(request);
}

function trimSlash(value: string) {
  return value.replace(/\/+$/, "");
}

function compactMessages(messages: ChatMessage[]) {
  const compacted: ChatMessage[] = [];

  for (const message of messages) {
    if (message.role === "tool") {
      compacted.push({
        ...message,
        content: typeof message.content === "string" ? message.content : ""
      });
      continue;
    }

    const hasToolCalls = Boolean(message.toolCalls?.length);
    if (typeof message.content === "string") {
      const content = message.content.trim();
      if (!content && !hasToolCalls) {
        continue;
      }
      compacted.push({ ...message, content });
      continue;
    }

    const blocks = message.content.filter((block) =>
      block.type === "text" ? block.text.trim().length > 0 : block.source.data.length > 0
    );
    if (blocks.length === 0 && !hasToolCalls) {
      continue;
    }
    compacted.push({ ...message, content: blocks });
  }

  return compacted;
}

function normalizeUsage(
  promptTokens: number | undefined,
  completionTokens: number | undefined,
  fallbackPromptChars: number,
  fallbackCompletionChars: number
): TokenUsage {
  const hasReported =
    typeof promptTokens === "number" ||
    typeof completionTokens === "number";
  const prompt = hasReported
    ? Math.max(0, Math.round(promptTokens || 0))
    : estimateTokensFromChars(fallbackPromptChars);
  const completion = hasReported
    ? Math.max(0, Math.round(completionTokens || 0))
    : estimateTokensFromChars(fallbackCompletionChars);

  return {
    promptTokens: prompt,
    completionTokens: completion,
    totalTokens: prompt + completion,
    estimated: !hasReported
  };
}

function estimateTokensFromChars(chars: number) {
  if (chars <= 0) {
    return 0;
  }
  return Math.max(1, Math.ceil(chars / 2));
}

function countChars(value: unknown): number {
  if (typeof value === "string") {
    return value.length;
  }
  try {
    return JSON.stringify(value).length;
  } catch {
    return 0;
  }
}

function parseRetryAfterMs(value: string | null): number | undefined {
  if (!value) {
    return undefined;
  }
  const seconds = Number(value);
  if (Number.isFinite(seconds) && seconds >= 0) {
    return Math.round(seconds * 1000);
  }
  const date = Date.parse(value);
  if (!Number.isNaN(date)) {
    return Math.max(0, date - Date.now());
  }
  return undefined;
}

async function readErrorBody(response: Response) {
  try {
    const text = await response.text();
    return text.slice(0, 500);
  } catch {
    return "";
  }
}

function httpError(config: ProviderConfig, model: string, status: number, details: string, retryAfterMs?: number) {
  return new LlmGatewayError(
    details || `${config.id} request failed with status ${status}`,
    {
      kind: "http",
      status,
      provider: config.id,
      model,
      retryable: isRetryableStatus(status),
      retryAfterMs
    }
  );
}

// ---------------------------------------------------------------------------
// OpenAI-compatible protocol
// ---------------------------------------------------------------------------

type OpenAiContentPart =
  | { type: "text"; text: string }
  | { type: "image_url"; image_url: { url: string } };

type OpenAiMessage = {
  role: "system" | "user" | "assistant" | "tool";
  content: string | OpenAiContentPart[] | null;
  tool_calls?: Array<{
    id: string;
    type: "function";
    function: { name: string; arguments: string };
  }>;
  tool_call_id?: string;
  name?: string;
};

type OpenAiPayload = {
  choices?: Array<{
    message?: {
      content?: string | null;
      reasoning_content?: string | null;
      tool_calls?: Array<{
        id?: string;
        type?: string;
        function?: { name?: string; arguments?: string };
      }>;
    };
    delta?: {
      content?: string | null;
      reasoning_content?: string | null;
    };
  }>;
  usage?: {
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
  };
  error?: { message?: string };
  base_resp?: { status_code?: number; status_msg?: string };
};

function toOpenAiMessage(message: ChatMessage): OpenAiMessage {
  if (message.role === "tool") {
    return {
      role: "tool",
      tool_call_id: message.toolCallId || "",
      content: typeof message.content === "string" ? message.content : ""
    };
  }

  const toolCalls = message.toolCalls?.length
    ? message.toolCalls.map((call) => ({
        id: call.id,
        type: "function" as const,
        function: { name: call.name, arguments: call.arguments }
      }))
    : undefined;

  if (typeof message.content === "string") {
    return {
      role: message.role,
      content: toolCalls ? message.content || null : message.content,
      ...(toolCalls ? { tool_calls: toolCalls } : {})
    };
  }

  return {
    role: message.role,
    content: message.content.map((block): OpenAiContentPart => {
      if (block.type === "text") {
        return { type: "text", text: block.text };
      }

      const image = block as ImageContentBlock;
      return {
        type: "image_url",
        image_url: {
          url: `data:${image.source.media_type};base64,${image.source.data}`
        }
      };
    }),
    ...(toolCalls ? { tool_calls: toolCalls } : {})
  };
}

async function callOpenAiCompatibleProvider(
  request: ProviderCallRequest
): Promise<ProviderCallResult> {
  const { config, model } = request;
  const compacted = compactMessages(request.messages);
  const messages: OpenAiMessage[] = [
    ...(request.system ? [{ role: "system" as const, content: request.system }] : []),
    ...compacted.map(toOpenAiMessage)
  ];
  const maxTokensField = config.maxTokensField || "max_tokens";
  const body: Record<string, unknown> = {
    model,
    messages,
    [maxTokensField]: request.maxTokens,
    stream: request.stream,
    ...(request.temperature !== undefined ? { temperature: request.temperature } : {}),
    ...(request.stream && config.includeStreamUsage !== false
      ? { stream_options: { include_usage: true } }
      : {}),
    ...(!request.stream && request.tools?.length
      ? {
          tools: request.tools.map((tool) => ({
            type: "function",
            function: {
              name: tool.name,
              description: tool.description,
              parameters: tool.parameters
            }
          }))
        }
      : {}),
    ...(config.extraBody || {}),
    ...(request.extraBody || {})
  };

  const url = `${trimSlash(config.baseUrl)}${config.path}`;
  const sendRequest = (payloadBody: Record<string, unknown>) =>
    fetch(url, {
      method: "POST",
      headers: {
        authorization: `Bearer ${config.apiKey}`,
        "content-type": "application/json",
        ...(config.headers || {})
      },
      body: JSON.stringify(payloadBody),
      signal: request.signal
    });

  let response = await sendRequest(body);

  if (!response.ok) {
    const details = await readErrorBody(response);
    // 部分 OpenAI 兼容服务（如旧版 DashScope）不识别 stream_options：
    // 若因此返回 400，则去掉该字段重试一次，退化为估算 token 用量。
    if (
      response.status === 400 &&
      request.stream &&
      "stream_options" in body &&
      /stream_options|include_usage/i.test(details)
    ) {
      const { stream_options: _ignored, ...bodyWithoutStreamUsage } = body;
      response = await sendRequest(bodyWithoutStreamUsage);
      if (!response.ok) {
        const retryDetails = await readErrorBody(response);
        throw httpError(
          config,
          model,
          response.status,
          retryDetails,
          parseRetryAfterMs(response.headers.get("retry-after"))
        );
      }
    } else {
      throw httpError(
        config,
        model,
        response.status,
        details,
        parseRetryAfterMs(response.headers.get("retry-after"))
      );
    }
  }

  if (!request.stream) {
    const payload = (await response.json()) as OpenAiPayload;
    if (payload.error?.message) {
      throw new LlmGatewayError(payload.error.message, {
        kind: "invalid_response",
        provider: config.id,
        model,
        retryable: false
      });
    }
    if (payload.base_resp?.status_code && payload.base_resp.status_code !== 0) {
      throw new LlmGatewayError(
        payload.base_resp.status_msg || "upstream returned a non-zero status code",
        {
          kind: "invalid_response",
          provider: config.id,
          model,
          retryable: false
        }
      );
    }

    const message = payload.choices?.[0]?.message;
    const content = (message?.content || "").trim();
    const reasoning = (message?.reasoning_content || "").trim();
    const toolCalls: ToolCall[] = (message?.tool_calls || [])
      .filter((call) => Boolean(call?.function?.name))
      .map((call, index) => ({
        id: call.id || `call_${index}`,
        name: call.function?.name || "",
        arguments: call.function?.arguments || "{}"
      }));
    if (!content && !reasoning && toolCalls.length === 0) {
      throw new LlmGatewayError("model returned empty content", {
        kind: "invalid_response",
        provider: config.id,
        model,
        retryable: true
      });
    }

    const promptChars = countChars(messages);
    return {
      text: content,
      reasoning,
      toolCalls,
      usage: normalizeUsage(
        payload.usage?.prompt_tokens,
        payload.usage?.completion_tokens,
        promptChars,
        content.length + reasoning.length + countChars(toolCalls)
      )
    };
  }

  if (!response.body) {
    throw new LlmGatewayError("stream response has no body", {
      kind: "invalid_response",
      provider: config.id,
      model,
      retryable: true
    });
  }

  let text = "";
  let reasoning = "";
  let promptTokens: number | undefined;
  let completionTokens: number | undefined;

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const handleEvent = (rawEvent: string) => {
    const dataLines = rawEvent
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.replace(/^data:\s?/, ""));

    for (const line of dataLines) {
      if (!line || line === "[DONE]") {
        continue;
      }

      let payload: OpenAiPayload;
      try {
        payload = JSON.parse(line) as OpenAiPayload;
      } catch {
        continue;
      }

      if (payload.error?.message) {
        throw new LlmGatewayError(payload.error.message, {
          kind: "invalid_response",
          provider: config.id,
          model,
          retryable: false
        });
      }

      if (payload.base_resp?.status_code && payload.base_resp.status_code !== 0) {
        throw new LlmGatewayError(
          payload.base_resp.status_msg || "upstream returned a non-zero status code",
          {
            kind: "invalid_response",
            provider: config.id,
            model,
            retryable: false
          }
        );
      }

      if (payload.usage) {
        if (typeof payload.usage.prompt_tokens === "number") {
          promptTokens = payload.usage.prompt_tokens;
        }
        if (typeof payload.usage.completion_tokens === "number") {
          completionTokens = payload.usage.completion_tokens;
        }
      }

      for (const choice of payload.choices || []) {
        const reasoningDelta = choice.delta?.reasoning_content;
        const contentDelta = choice.delta?.content;

        if (reasoningDelta) {
          reasoning += reasoningDelta;
          request.onThinkingDelta?.(reasoningDelta);
        }

        if (contentDelta) {
          text += contentDelta;
          request.onDelta?.(contentDelta);
        }
      }
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      break;
    }

    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split(/\r?\n\r?\n/);
    buffer = events.pop() ?? "";
    for (const event of events) {
      handleEvent(event);
    }
  }

  if (buffer.trim()) {
    handleEvent(buffer);
  }

  if (!text && !reasoning) {
    throw new LlmGatewayError("model stream ended without content", {
      kind: "invalid_response",
      provider: config.id,
      model,
      retryable: true
    });
  }

  const promptChars = countChars(messages);
  return {
    text,
    reasoning,
    usage: normalizeUsage(promptTokens, completionTokens, promptChars, text.length + reasoning.length)
  };
}

// ---------------------------------------------------------------------------
// Anthropic Messages protocol
// ---------------------------------------------------------------------------

type AnthropicContentBlock =
  | { type: "text"; text: string }
  | {
      type: "image";
      source: { type: "base64"; media_type: string; data: string };
    }
  | { type: "tool_use"; id: string; name: string; input: Record<string, unknown> }
  | { type: "tool_result"; tool_use_id: string; content: string };

type AnthropicMessage = {
  role: "user" | "assistant";
  content: string | AnthropicContentBlock[];
};

type AnthropicPayload = {
  content?: Array<{
    type?: string;
    text?: string;
    thinking?: string;
    id?: string;
    name?: string;
    input?: unknown;
  }>;
  usage?: { input_tokens?: number; output_tokens?: number };
  error?: { message?: string; type?: string };
  type?: string;
  delta?: {
    type?: string;
    text?: string;
    thinking?: string;
    reasoning_content?: string;
    stop_reason?: string;
  };
  message?: {
    usage?: { input_tokens?: number; output_tokens?: number };
  };
  content_block?: { type?: string; thinking?: string; text?: string };
};

function parseToolInput(argumentsText: string): Record<string, unknown> {
  try {
    const parsed = JSON.parse(argumentsText);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
  } catch {
    // 无法解析时传空对象，参数校验会由工具循环反馈给模型重新生成
  }
  return {};
}

function toAnthropicMessage(message: ChatMessage): AnthropicMessage {
  if (message.role === "tool") {
    return {
      role: "user",
      content: [
        {
          type: "tool_result",
          tool_use_id: message.toolCallId || "",
          content: typeof message.content === "string" ? message.content : ""
        }
      ]
    };
  }

  const role = message.role === "assistant" ? "assistant" : "user";

  if (typeof message.content === "string") {
    return { role, content: message.content };
  }

  return {
    role,
    content: message.content.map((block): AnthropicContentBlock => {
      if (block.type === "text") {
        const textBlock = block as TextContentBlock;
        return { type: "text", text: textBlock.text };
      }
      const image = block as ImageContentBlock;
      return {
        type: "image",
        source: {
          type: "base64",
          media_type: image.source.media_type,
          data: image.source.data
        }
      };
    })
  };
}

/** Anthropic 要求 tool_result 放在 user 消息里且相邻结果合并到同一条 user 消息 */
function toAnthropicMessages(messages: ChatMessage[]): AnthropicMessage[] {
  const result: AnthropicMessage[] = [];

  for (const message of messages) {
    if (message.role === "assistant" && message.toolCalls?.length) {
      const blocks: AnthropicContentBlock[] = [];
      const textContent =
        typeof message.content === "string" ? message.content.trim() : "";
      if (textContent) {
        blocks.push({ type: "text", text: textContent });
      }
      for (const call of message.toolCalls) {
        blocks.push({
          type: "tool_use",
          id: call.id,
          name: call.name,
          input: parseToolInput(call.arguments)
        });
      }
      result.push({ role: "assistant", content: blocks });
      continue;
    }

    if (message.role === "tool") {
      const toolResultBlock: AnthropicContentBlock = {
        type: "tool_result",
        tool_use_id: message.toolCallId || "",
        content: typeof message.content === "string" ? message.content : ""
      };
      const last = result[result.length - 1];
      if (
        last &&
        last.role === "user" &&
        Array.isArray(last.content) &&
        last.content.every((block) => block.type === "tool_result")
      ) {
        last.content.push(toolResultBlock);
      } else {
        result.push({ role: "user", content: [toolResultBlock] });
      }
      continue;
    }

    result.push(toAnthropicMessage(message));
  }

  return result;
}

async function callAnthropicProvider(
  request: ProviderCallRequest
): Promise<ProviderCallResult> {
  const { config, model } = request;
  const compacted = compactMessages(request.messages);
  const body: Record<string, unknown> = {
    model,
    max_tokens: request.maxTokens,
    stream: request.stream,
    messages: toAnthropicMessages(compacted),
    ...(request.system ? { system: request.system } : {}),
    ...(request.temperature !== undefined ? { temperature: request.temperature } : {}),
    ...(request.enableThinking
      ? { thinking: { type: "enabled", budget_tokens: 1024 } }
      : {}),
    ...(!request.stream && request.tools?.length
      ? {
          tools: request.tools.map((tool) => ({
            name: tool.name,
            description: tool.description,
            input_schema: tool.parameters
          }))
        }
      : {}),
    ...(config.extraBody || {}),
    ...(request.extraBody || {})
  };

  const response = await fetch(`${trimSlash(config.baseUrl)}${config.path}`, {
    method: "POST",
    headers: {
      "anthropic-version": "2023-06-01",
      "content-type": "application/json",
      "x-api-key": config.apiKey,
      ...(config.headers || {})
    },
    body: JSON.stringify(body),
    signal: request.signal
  });

  if (!response.ok) {
    const details = await readErrorBody(response);
    throw httpError(
      config,
      model,
      response.status,
      details,
      parseRetryAfterMs(response.headers.get("retry-after"))
    );
  }

  if (!request.stream) {
    const payload = (await response.json()) as AnthropicPayload;
    if (payload.error?.message) {
      throw new LlmGatewayError(payload.error.message, {
        kind: "invalid_response",
        provider: config.id,
        model,
        retryable: false
      });
    }

    const content = (payload.content || [])
      .filter((block) => block.type === "text" && block.text)
      .map((block) => block.text)
      .join("\n")
      .trim();
    const reasoning = (payload.content || [])
      .filter((block) => block.type === "thinking" && block.thinking)
      .map((block) => block.thinking)
      .join("\n")
      .trim();
    const toolCalls: ToolCall[] = (payload.content || [])
      .filter((block) => block.type === "tool_use" && block.name)
      .map((block, index) => ({
        id: block.id || `tool_${index}`,
        name: block.name || "",
        arguments: JSON.stringify(block.input ?? {})
      }));

    if (!content && !reasoning && toolCalls.length === 0) {
      throw new LlmGatewayError("model returned empty content", {
        kind: "invalid_response",
        provider: config.id,
        model,
        retryable: true
      });
    }

    return {
      text: content,
      reasoning,
      toolCalls,
      usage: normalizeUsage(
        payload.usage?.input_tokens,
        payload.usage?.output_tokens,
        countChars(body.messages),
        content.length + reasoning.length + countChars(toolCalls)
      )
    };
  }

  if (!response.body) {
    throw new LlmGatewayError("stream response has no body", {
      kind: "invalid_response",
      provider: config.id,
      model,
      retryable: true
    });
  }

  let text = "";
  let reasoning = "";
  let promptTokens: number | undefined;
  let completionTokens: number | undefined;

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const handleEvent = (rawEvent: string) => {
    const dataLines = rawEvent
      .split(/\r?\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.replace(/^data:\s?/, ""));

    for (const line of dataLines) {
      if (!line || line === "[DONE]") {
        continue;
      }

      let payload: AnthropicPayload;
      try {
        payload = JSON.parse(line) as AnthropicPayload;
      } catch {
        continue;
      }

      if (payload.type === "error" || payload.error?.message) {
        throw new LlmGatewayError(
          payload.error?.message || "anthropic stream returned an error",
          {
            kind: "invalid_response",
            provider: config.id,
            model,
            retryable: false
          }
        );
      }

      if (payload.type === "message_start" && typeof payload.message?.usage?.input_tokens === "number") {
        promptTokens = payload.message.usage.input_tokens;
      }

      if (payload.delta?.text) {
        text += payload.delta.text;
        request.onDelta?.(payload.delta.text);
      }

      if (payload.delta?.thinking) {
        reasoning += payload.delta.thinking;
        request.onThinkingDelta?.(payload.delta.thinking);
      }

      if (payload.delta?.reasoning_content) {
        reasoning += payload.delta.reasoning_content;
        request.onThinkingDelta?.(payload.delta.reasoning_content);
      }

      if (payload.delta?.type === "text_delta" && payload.delta.text === undefined && payload.content_block?.text) {
        // no-op: kept for compatibility with providers that stream via content_block
      }

      if (payload.content_block?.thinking && !payload.delta?.thinking) {
        reasoning += payload.content_block.thinking;
        request.onThinkingDelta?.(payload.content_block.thinking);
      }

      const reportedOutput = payload.usage?.output_tokens ?? payload.message?.usage?.output_tokens;
      if (typeof reportedOutput === "number") {
        completionTokens = reportedOutput;
      }

      if (payload.type === "message_delta" && typeof payload.usage?.input_tokens === "number") {
        promptTokens = payload.usage.input_tokens;
      }
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      break;
    }

    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split(/\r?\n\r?\n/);
    buffer = events.pop() ?? "";
    for (const event of events) {
      handleEvent(event);
    }
  }

  if (buffer.trim()) {
    handleEvent(buffer);
  }

  if (!text && !reasoning) {
    throw new LlmGatewayError("model stream ended without content", {
      kind: "invalid_response",
      provider: config.id,
      model,
      retryable: true
    });
  }

  return {
    text,
    reasoning,
    usage: normalizeUsage(
      promptTokens,
      completionTokens,
      countChars(body.messages),
      text.length + reasoning.length
    )
  };
}
