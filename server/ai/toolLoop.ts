import { chatCompletion } from "./gateway.js";
import type { ChatMessage, TokenUsage, ToolCall, ToolDefinition } from "./types.js";

/**
 * 通用工具调用循环（Agent Loop）。
 *
 * 一轮循环 = 调一次模型 → 若模型返回 tool_calls：
 *   1. 解析参数（JSON）并用 JSON Schema 做确定性校验；
 *   2. 执行工具（异常 / 未知工具 / 参数非法都转成结构化错误回传给模型，让它自纠）；
 *   3. 把 assistant(tool_calls) 与 tool(result) 写回消息列表，进入下一轮。
 * 模型不再调用工具时，其文本输出即最终答案。
 *
 * 边界：步数上限、单步超时、工具超时、结果截断、可选 AbortSignal；步数耗尽以 stoppedBy="max_steps" 结束，不抛异常。
 */

export type AgentToolContext = {
  callId: string;
  step: number;
};

export type AgentTool = ToolDefinition & {
  execute: (
    input: Record<string, unknown>,
    context: AgentToolContext
  ) => unknown | Promise<unknown>;
};

export type AgentTraceStep = {
  index: number;
  type: "llm" | "tool";
  ok: boolean;
  latencyMs: number;
  provider?: string;
  model?: string;
  textPreview?: string;
  toolCalls?: string[];
  usage?: TokenUsage;
  toolName?: string;
  toolCallId?: string;
  argumentsText?: string;
  argumentsValid?: boolean;
  resultPreview?: string;
  error?: string;
};

export type RunToolAgentOptions = {
  task: string;
  system: string;
  prompt: string;
  tools: AgentTool[];
  maxSteps?: number;
  maxTokensPerStep?: number;
  timeoutMsPerStep?: number;
  maxToolResultChars?: number;
  provider?: string;
  fallbacks?: string[];
  model?: string;
  signal?: AbortSignal;
  onTrace?: (step: AgentTraceStep) => void;
};

export type RunToolAgentResult = {
  finalText: string;
  stoppedBy: "final_answer" | "max_steps" | "aborted";
  steps: AgentTraceStep[];
  toolCallCount: number;
  usage: TokenUsage;
  provider?: string;
  model?: string;
  latencyMs: number;
};

export type ToolArgumentValidation =
  | { ok: true }
  | { ok: false; errors: string[] };

export function validateToolArguments(
  schema: Record<string, unknown>,
  value: unknown
): ToolArgumentValidation {
  const errors: string[] = [];
  validateValue(schema, value, "$", errors);
  return errors.length ? { ok: false, errors } : { ok: true };
}

function validateValue(
  schema: Record<string, unknown>,
  value: unknown,
  location: string,
  errors: string[]
) {
  if (Array.isArray(schema.enum) && !schema.enum.includes(value)) {
    errors.push(`${location} 必须是 ${schema.enum.map((item) => JSON.stringify(item)).join(" / ")} 之一`);
    return;
  }

  const expectedType =
    typeof schema.type === "string"
      ? schema.type
      : schema.properties && typeof schema.properties === "object"
        ? "object"
        : undefined;

  if (!expectedType) {
    return;
  }

  if (expectedType === "object") {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      errors.push(`${location} 必须是对象`);
      return;
    }
    const record = value as Record<string, unknown>;
    const required = Array.isArray(schema.required) ? schema.required : [];
    for (const key of required) {
      if (typeof key === "string" && !(key in record)) {
        errors.push(`${location}.${key} 为必填字段`);
      }
    }
    const properties =
      schema.properties && typeof schema.properties === "object"
        ? (schema.properties as Record<string, Record<string, unknown>>)
        : {};
    for (const [key, propertySchema] of Object.entries(properties)) {
      if (key in record && record[key] !== undefined) {
        validateValue(propertySchema, record[key], `${location}.${key}`, errors);
      }
    }
    if (schema.additionalProperties === false) {
      for (const key of Object.keys(record)) {
        if (!(key in properties)) {
          errors.push(`${location}.${key} 不是允许的参数`);
        }
      }
    }
    return;
  }

  if (expectedType === "array") {
    if (!Array.isArray(value)) {
      errors.push(`${location} 必须是数组`);
      return;
    }
    const itemSchema =
      schema.items && typeof schema.items === "object"
        ? (schema.items as Record<string, unknown>)
        : undefined;
    if (itemSchema) {
      value.forEach((item, index) => validateValue(itemSchema, item, `${location}[${index}]`, errors));
    }
    if (typeof schema.minItems === "number" && value.length < schema.minItems) {
      errors.push(`${location} 至少需要 ${schema.minItems} 项`);
    }
    if (typeof schema.maxItems === "number" && value.length > schema.maxItems) {
      errors.push(`${location} 最多允许 ${schema.maxItems} 项`);
    }
    return;
  }

  if (expectedType === "string") {
    if (typeof value !== "string") {
      errors.push(`${location} 必须是字符串`);
      return;
    }
    if (typeof schema.minLength === "number" && value.trim().length < schema.minLength) {
      errors.push(`${location} 长度至少为 ${schema.minLength}`);
    }
    if (typeof schema.maxLength === "number" && value.length > schema.maxLength) {
      errors.push(`${location} 长度最多为 ${schema.maxLength}`);
    }
    return;
  }

  if (expectedType === "number" || expectedType === "integer") {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      errors.push(`${location} 必须是数字`);
      return;
    }
    if (expectedType === "integer" && !Number.isInteger(value)) {
      errors.push(`${location} 必须是整数`);
    }
    if (typeof schema.minimum === "number" && value < schema.minimum) {
      errors.push(`${location} 不能小于 ${schema.minimum}`);
    }
    if (typeof schema.maximum === "number" && value > schema.maximum) {
      errors.push(`${location} 不能大于 ${schema.maximum}`);
    }
    return;
  }

  if (expectedType === "boolean") {
    if (typeof value !== "boolean") {
      errors.push(`${location} 必须是布尔值`);
    }
  }
}

export function parseToolArguments(
  argumentsText: string
): { ok: true; value: unknown } | { ok: false; error: string } {
  const text = argumentsText.trim();
  if (!text) {
    return { ok: true, value: {} };
  }
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { ok: false, error: "参数必须是 JSON 对象" };
    }
    return { ok: true, value: parsed };
  } catch (error) {
    return {
      ok: false,
      error: error instanceof Error ? error.message : "JSON 解析失败"
    };
  }
}

export async function runToolAgent(options: RunToolAgentOptions): Promise<RunToolAgentResult> {
  const startedAt = Date.now();
  const maxSteps = Math.max(1, Math.floor(options.maxSteps ?? 6));
  const toolsByName = new Map(options.tools.map((tool) => [tool.name, tool]));
  const toolDefinitions: ToolDefinition[] = options.tools.map((tool) => ({
    name: tool.name,
    description: tool.description,
    parameters: tool.parameters
  }));
  const messages: ChatMessage[] = [{ role: "user", content: options.prompt }];
  const steps: AgentTraceStep[] = [];
  const usage: TokenUsage = {
    promptTokens: 0,
    completionTokens: 0,
    totalTokens: 0,
    estimated: false
  };

  let toolCallCount = 0;
  let provider: string | undefined;
  let model: string | undefined;
  let finalText = "";
  let stoppedBy: RunToolAgentResult["stoppedBy"] = "max_steps";

  const recordStep = (step: AgentTraceStep) => {
    steps.push(step);
    options.onTrace?.(step);
  };

  for (let stepIndex = 0; stepIndex < maxSteps; stepIndex += 1) {
    if (options.signal?.aborted) {
      stoppedBy = "aborted";
      break;
    }

    const llmStartedAt = Date.now();
    let result;
    try {
      result = await chatCompletion({
        task: options.task,
        provider: options.provider,
        fallbacks: options.fallbacks,
        model: options.model,
        system: options.system,
        messages: [...messages],
        tools: toolDefinitions,
        maxTokens: options.maxTokensPerStep ?? 1600,
        timeoutMs: options.timeoutMsPerStep ?? 30000,
        signal: options.signal
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      recordStep({
        index: steps.length,
        type: "llm",
        ok: false,
        latencyMs: Date.now() - llmStartedAt,
        error: message
      });
      throw error;
    }

    provider = result.provider;
    model = result.model;
    accumulateUsage(usage, result.usage);
    recordStep({
      index: steps.length,
      type: "llm",
      ok: true,
      latencyMs: result.latencyMs,
      provider: result.provider,
      model: result.model,
      textPreview: truncateText(result.text, 200),
      toolCalls: result.toolCalls.map((call) => call.name),
      usage: result.usage
    });

    const assistantText = result.text.trim();

    if (result.toolCalls.length === 0) {
      finalText = assistantText;
      stoppedBy = "final_answer";
      break;
    }

    messages.push({
      role: "assistant",
      content: assistantText,
      toolCalls: result.toolCalls
    });

    for (const call of result.toolCalls) {
      toolCallCount += 1;
      const toolStartedAt = Date.now();
      const outcome = await executeToolCall(call, toolsByName, options.tools, stepIndex + 1);
      const content = truncateText(
        JSON.stringify(
          outcome.error !== undefined
            ? { ok: false, error: outcome.error }
            : { ok: true, result: outcome.result ?? null }
        ),
        options.maxToolResultChars ?? 4000
      );

      messages.push({
        role: "tool",
        toolCallId: call.id,
        name: call.name,
        content
      });

      recordStep({
        index: steps.length,
        type: "tool",
        ok: outcome.error === undefined,
        latencyMs: Date.now() - toolStartedAt,
        toolName: call.name,
        toolCallId: call.id,
        argumentsText: truncateText(call.arguments, 500),
        argumentsValid: outcome.argumentsValid,
        resultPreview: truncateText(content, 300),
        error: outcome.error
      });
    }
  }

  if (stoppedBy === "max_steps" && finalText === "" && steps.length > 0) {
    // 步数耗尽仍没有最终回答：保留最后一条模型文本，便于调用方兜底
    finalText = "";
  }

  return {
    finalText,
    stoppedBy,
    steps,
    toolCallCount,
    usage,
    provider,
    model,
    latencyMs: Date.now() - startedAt
  };
}

async function executeToolCall(
  call: ToolCall,
  toolsByName: Map<string, AgentTool>,
  allTools: AgentTool[],
  step: number
): Promise<{ argumentsValid: boolean; result?: unknown; error?: string }> {
  const tool = toolsByName.get(call.name);
  if (!tool) {
    return {
      argumentsValid: false,
      error: `未知工具「${call.name}」，可用工具：${allTools.map((item) => item.name).join("、") || "无"}`
    };
  }

  const parsed = parseToolArguments(call.arguments);
  if (!parsed.ok) {
    return { argumentsValid: false, error: `参数不是合法的 JSON 对象：${parsed.error}` };
  }

  const validation = validateToolArguments(tool.parameters, parsed.value);
  if (!validation.ok) {
    return {
      argumentsValid: false,
      error: `参数校验失败：${validation.errors.join("；")}`
    };
  }

  try {
    const result = await tool.execute(parsed.value as Record<string, unknown>, {
      callId: call.id,
      step
    });
    return { argumentsValid: true, result };
  } catch (error) {
    return {
      argumentsValid: true,
      error: `工具执行失败：${error instanceof Error ? error.message : String(error)}`
    };
  }
}

function accumulateUsage(target: TokenUsage, usage: TokenUsage) {
  target.promptTokens += usage.promptTokens;
  target.completionTokens += usage.completionTokens;
  target.totalTokens += usage.totalTokens;
  target.estimated = target.estimated || usage.estimated;
}

function truncateText(value: string, maxChars: number) {
  if (value.length <= maxChars) {
    return value;
  }
  return `${value.slice(0, maxChars)}…(+${value.length - maxChars} chars)`;
}
