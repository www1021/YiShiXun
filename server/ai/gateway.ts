import { LlmGatewayError } from "./errors.js";
import { callProvider } from "./providers.js";
import { observeGeneration, summarizeMessages, summarizeText } from "../observability.js";
import type {
  ChatMessage,
  GatewayAttempt,
  ProviderConfig,
  ProviderProtocol,
  TokenUsage,
  ToolCall,
  ToolDefinition
} from "./types.js";
import { recordLlmCall, type LlmCallRecord } from "./usageStore.js";

export * from "./types.js";
export { LlmGatewayError } from "./errors.js";

export type GatewayRequest = {
  provider?: string;
  fallbacks?: string[];
  model?: string;
  system?: string;
  messages: ChatMessage[];
  /** 工具定义；仅非流式调用生效 */
  tools?: ToolDefinition[];
  maxTokens?: number;
  temperature?: number;
  enableThinking?: boolean;
  signal?: AbortSignal;
  timeoutMs?: number;
  maxRetries?: number;
  task?: string;
  extraBody?: Record<string, unknown>;
};

export type GatewayStreamRequest = GatewayRequest & {
  onDelta?: (text: string) => void;
  onThinkingDelta?: (text: string) => void;
};

export type GatewayResult = {
  text: string;
  reasoning: string;
  toolCalls: ToolCall[];
  provider: string;
  model: string;
  protocol: ProviderProtocol;
  usage: TokenUsage;
  latencyMs: number;
  attempts: GatewayAttempt[];
  fallbackUsed: boolean;
  task: string;
};

const registeredProviders = new Map<string, ProviderConfig>();
const BUILTIN_PROVIDER_IDS = ["qwen", "mimo", "minimax", "ollama"] as const;

export function registerProvider(config: ProviderConfig) {
  registeredProviders.set(config.id, config);
}

export function clearRegisteredProviders() {
  registeredProviders.clear();
}

function envValue(...names: string[]) {
  for (const name of names) {
    const value = process.env[name];
    if (typeof value === "string" && value.trim()) {
      return value.trim();
    }
  }
  return "";
}

function trimSlash(value: string) {
  return value.replace(/\/+$/, "");
}

function buildBuiltinProvider(id: string): ProviderConfig | undefined {
  if (id === "qwen") {
    const apiKey = envValue("QWEN_API_KEY", "DASHSCOPE_API_KEY", "AI_API_KEY");
    if (!apiKey) {
      return undefined;
    }
    return {
      id: "qwen",
      protocol: "openai",
      baseUrl: trimSlash(
        envValue("QWEN_BASE_URL", "DASHSCOPE_BASE_URL", "AI_BASE_URL") ||
          "https://dashscope.aliyuncs.com/compatible-mode/v1"
      ),
      apiKey,
      model: envValue("QWEN_MODEL", "AI_MODEL") || "qwen3-vl-plus",
      path: "/chat/completions",
      includeStreamUsage: true
    };
  }

  if (id === "mimo") {
    const apiKey = envValue("MIMO_ANTHROPIC_API_KEY");
    if (!apiKey) {
      return undefined;
    }
    return {
      id: "mimo",
      protocol: "anthropic",
      baseUrl: trimSlash(
        envValue("MIMO_ANTHROPIC_BASE_URL") || "https://token-plan-cn.xiaomimimo.com/anthropic"
      ),
      apiKey,
      model: envValue("MIMO_MODEL") || "mimo-v2.5",
      path: "/v1/messages"
    };
  }

  if (id === "minimax") {
    const apiKey = envValue("MINIMAX_API_KEY");
    if (!apiKey) {
      return undefined;
    }
    return {
      id: "minimax",
      protocol: "openai",
      baseUrl: trimSlash(envValue("MINIMAX_BASE_URL") || "https://api.minimax.io"),
      apiKey,
      model: envValue("MINIMAX_MODEL") || "MiniMax-M3",
      path: "/v1/chat/completions",
      maxTokensField: "max_completion_tokens",
      includeStreamUsage: false,
      extraBody: { thinking: { type: "adaptive" }, reasoning_split: true }
    };
  }

  if (id === "ollama") {
    const baseUrl = envValue("OLLAMA_BASE_URL");
    if (!baseUrl) {
      return undefined;
    }
    return {
      id: "ollama",
      protocol: "openai",
      baseUrl: trimSlash(baseUrl),
      apiKey: envValue("OLLAMA_API_KEY") || "ollama",
      model: envValue("OLLAMA_MODEL") || "qwen2.5:7b",
      path: "/chat/completions",
      includeStreamUsage: true
    };
  }

  return undefined;
}

export function resolveProviderConfig(id: string): ProviderConfig | undefined {
  const registered = registeredProviders.get(id);
  if (registered) {
    return registered;
  }
  return buildBuiltinProvider(id);
}

export function listChatProviders() {
  const ids = [...BUILTIN_PROVIDER_IDS, ...registeredProviders.keys()];
  const seen = new Set<string>();
  return ids
    .filter((id) => {
      if (seen.has(id)) {
        return false;
      }
      seen.add(id);
      return true;
    })
    .map((id) => {
      const config = resolveProviderConfig(id);
      return {
        id,
        configured: Boolean(config),
        protocol: config?.protocol ?? null,
        model: config?.model ?? null
      };
    });
}

export function hasConfiguredChatProvider() {
  return listChatProviders().some((provider) => provider.configured);
}

function defaultTimeoutMs() {
  const value = Number(process.env.LLM_TIMEOUT_MS || 30000);
  return Number.isFinite(value) && value > 0 ? value : 30000;
}

function defaultMaxRetries() {
  const value = Number(process.env.LLM_MAX_RETRIES ?? 2);
  return Number.isFinite(value) && value >= 0 ? Math.floor(value) : 2;
}

function defaultFallbackOrder() {
  const raw = process.env.LLM_FALLBACK_ORDER;
  if (raw !== undefined) {
    return raw
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  }
  return ["qwen", "mimo", "minimax"];
}

function resolveProviderChain(request: GatewayRequest) {
  const preferred = request.provider || envValue("LLM_DEFAULT_PROVIDER") || "qwen";
  const fallbacks = request.fallbacks ?? defaultFallbackOrder();
  const ids = [preferred, ...fallbacks];
  const seen = new Set<string>();
  const chain: Array<{ config: ProviderConfig }> = [];

  for (const id of ids) {
    if (!id || seen.has(id)) {
      continue;
    }
    seen.add(id);
    const config = resolveProviderConfig(id);
    if (config) {
      chain.push({ config });
    }
  }

  if (chain.length === 0) {
    throw new LlmGatewayError(
      `未配置可用的模型服务商（尝试：${ids.join("、") || "无"}）`,
      { kind: "no_provider", retryable: false }
    );
  }

  return chain;
}

function retryBackoffMs(attempt: number, retryAfterMs?: number) {
  const maxDelay = Number(process.env.LLM_RETRY_MAX_DELAY_MS || 8000);
  const base = Number(process.env.LLM_RETRY_BASE_MS || 400);
  const jitterRange = Number(process.env.LLM_RETRY_JITTER_MS ?? 120);
  if (retryAfterMs !== undefined) {
    return Math.max(0, Math.min(retryAfterMs, maxDelay));
  }
  const exponential = Math.min(maxDelay, base * 2 ** Math.max(0, attempt - 1));
  const jitter = jitterRange > 0 ? Math.random() * jitterRange : 0;
  return Math.round(exponential + jitter);
}

function sleep(ms: number, signal?: AbortSignal) {
  if (ms <= 0) {
    return Promise.resolve();
  }
  return new Promise<void>((resolve) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    if (signal) {
      if (signal.aborted) {
        clearTimeout(timer);
        resolve();
        return;
      }
      signal.addEventListener("abort", onAbort, { once: true });
    }
  });
}

type NormalizedError = {
  kind: LlmGatewayError["kind"];
  message: string;
  status?: number;
  retryable: boolean;
  retryAfterMs?: number;
};

function normalizeError(
  error: unknown,
  options: { timedOut: boolean; externalAborted: boolean }
): NormalizedError {
  if (options.externalAborted) {
    return { kind: "aborted", message: "request aborted", retryable: false };
  }

  if (options.timedOut) {
    return { kind: "timeout", message: "model request timed out", retryable: true };
  }

  if (error instanceof LlmGatewayError) {
    return {
      kind: error.kind,
      message: error.message,
      status: error.status,
      retryable: error.retryable,
      retryAfterMs: error.retryAfterMs
    };
  }

  const name = error instanceof Error ? error.name : "";
  if (name === "AbortError") {
    return { kind: "aborted", message: "model request aborted", retryable: false };
  }

  const message = error instanceof Error ? error.message : String(error);
  if (
    error instanceof TypeError ||
    /fetch failed|ECONNREFUSED|ECONNRESET|ETIMEDOUT|socket hang up|network/i.test(message)
  ) {
    return { kind: "network", message, retryable: true };
  }

  return { kind: "unknown", message, retryable: false };
}

function safeRecord(record: LlmCallRecord) {
  try {
    recordLlmCall(record);
  } catch (error) {
    console.warn(
      "[llm-gateway] failed to persist usage record:",
      error instanceof Error ? error.message : error
    );
  }
}

async function runGateway(
  request: GatewayStreamRequest,
  stream: boolean
): Promise<GatewayResult> {
  const startedAt = Date.now();
  const task = request.task || "chat";
  const maxRetries = request.maxRetries ?? defaultMaxRetries();
  const timeoutMs = request.timeoutMs ?? defaultTimeoutMs();
  const maxTokens = request.maxTokens ?? 2048;
  const traceName = `llm.${task}${stream ? ".stream" : ""}`;

  const primaryId = request.provider || envValue("LLM_DEFAULT_PROVIDER") || "qwen";
  const primaryConfig = resolveProviderConfig(primaryId);
  const compactedMessages = request.messages;

  return observeGeneration(
    traceName,
    {
      input: {
        system: summarizeText(request.system || "", 900),
        messages: summarizeMessages(compactedMessages)
      },
      model: request.model || primaryConfig?.model || "unconfigured",
      modelParameters: {
        maxTokens,
        ...(request.temperature !== undefined ? { temperature: request.temperature } : {}),
        stream: String(stream)
      },
      metadata: {
        task,
        provider: primaryId,
        protocol: primaryConfig?.protocol || "unknown"
      }
    },
    async (generation) => {
      let chain: Array<{ config: ProviderConfig }>;
      try {
        chain = resolveProviderChain(request);
      } catch (error) {
        generation.update({
          level: "ERROR",
          statusMessage: error instanceof Error ? error.message : "no provider configured"
        });
        throw error;
      }

      const attempts: GatewayAttempt[] = [];
      let lastError: LlmGatewayError | undefined;
      let streamLocked = false;

      for (let providerIndex = 0; providerIndex < chain.length; providerIndex += 1) {
        const config = chain[providerIndex]!.config;
        const model = request.model || config.model;
        const providerStartedAt = Date.now();
        let httpAttempts = 0;

        for (let attempt = 1; ; attempt += 1) {
          if (request.signal?.aborted) {
            throw new LlmGatewayError("request aborted", {
              kind: "aborted",
              provider: config.id,
              model,
              attempts
            });
          }

          httpAttempts = attempt;
          const controller = new AbortController();
          let timedOut = false;
          const timer = setTimeout(() => {
            timedOut = true;
            controller.abort();
          }, timeoutMs);
          const onExternalAbort = () => controller.abort();
          if (request.signal) {
            request.signal.addEventListener("abort", onExternalAbort, { once: true });
          }

          try {
            const providerResult = await callProvider({
              config,
              model,
              system: request.system,
              messages: compactedMessages,
              tools: request.tools,
              maxTokens,
              temperature: request.temperature,
              enableThinking: request.enableThinking,
              stream,
              signal: controller.signal,
              extraBody: request.extraBody,
              onDelta: stream
                ? (delta) => {
                    streamLocked = true;
                    request.onDelta?.(delta);
                  }
                : undefined,
              onThinkingDelta: stream
                ? (delta) => {
                    streamLocked = true;
                    request.onThinkingDelta?.(delta);
                  }
                : undefined
            });

            attempts.push({
              provider: config.id,
              model,
              ok: true,
              latencyMs: Date.now() - providerStartedAt,
              httpAttempts
            });

            const result: GatewayResult = {
              text: providerResult.text,
              reasoning: providerResult.reasoning,
              toolCalls: providerResult.toolCalls || [],
              provider: config.id,
              model,
              protocol: config.protocol,
              usage: providerResult.usage,
              latencyMs: Date.now() - startedAt,
              attempts,
              fallbackUsed: providerIndex > 0,
              task
            };

            safeRecord({
              task,
              provider: config.id,
              model,
              ok: true,
              latencyMs: result.latencyMs,
              promptTokens: result.usage.promptTokens,
              completionTokens: result.usage.completionTokens,
              totalTokens: result.usage.totalTokens,
              estimated: result.usage.estimated,
              httpAttempts,
              fallbackUsed: result.fallbackUsed,
              streamed: stream
            });

            generation.update({
              output: {
                text: summarizeText(result.text),
                toolCalls: result.toolCalls.map((call) => call.name),
                provider: config.id,
                model,
                fallbackUsed: result.fallbackUsed,
                httpAttempts,
                usage: result.usage
              }
            });

            return result;
          } catch (error) {
            const normalized = normalizeError(error, {
              timedOut,
              externalAborted: Boolean(request.signal?.aborted)
            });

            if (normalized.kind === "aborted") {
              generation.update({
                level: "ERROR",
                statusMessage: normalized.message
              });
              throw new LlmGatewayError(normalized.message, {
                kind: "aborted",
                provider: config.id,
                model,
                attempts,
                retryable: false,
                cause: error
              });
            }

            const canRetry =
              normalized.retryable &&
              attempt <= maxRetries &&
              !streamLocked &&
              !request.signal?.aborted;

            if (canRetry) {
              const delay = retryBackoffMs(attempt, normalized.retryAfterMs);
              generation.update({
                statusMessage: `retry ${attempt}/${maxRetries} on ${config.id}: ${normalized.message}`
              });
              await sleep(delay, request.signal);
              continue;
            }

            attempts.push({
              provider: config.id,
              model,
              ok: false,
              status: normalized.status,
              errorType: normalized.kind,
              errorMessage: normalized.message,
              latencyMs: Date.now() - providerStartedAt,
              httpAttempts
            });

            lastError = new LlmGatewayError(normalized.message, {
              kind: normalized.kind,
              status: normalized.status,
              provider: config.id,
              model,
              retryable: normalized.retryable,
              attempts: [...attempts],
              retryAfterMs: normalized.retryAfterMs,
              cause: error
            });
            break;
          } finally {
            clearTimeout(timer);
            if (request.signal) {
              request.signal.removeEventListener("abort", onExternalAbort);
            }
          }
        }

        if (streamLocked) {
          break;
        }
      }

      const finalError =
        lastError ||
        new LlmGatewayError("all model providers failed", {
          kind: "unknown",
          attempts,
          retryable: false
        });
      const lastAttempt = attempts[attempts.length - 1];

      safeRecord({
        task,
        provider: lastAttempt?.provider || primaryId,
        model: lastAttempt?.model || request.model || primaryConfig?.model || "unknown",
        ok: false,
        statusCode: finalError.status,
        errorType: finalError.kind,
        latencyMs: Date.now() - startedAt,
        promptTokens: 0,
        completionTokens: 0,
        totalTokens: 0,
        estimated: true,
        httpAttempts: lastAttempt?.httpAttempts || 1,
        fallbackUsed: attempts.length > 1,
        streamed: stream
      });

      generation.update({
        level: "ERROR",
        statusMessage: finalError.message,
        output: { attempts }
      });

      throw new LlmGatewayError(finalError.message, {
        kind: finalError.kind,
        status: finalError.status,
        provider: finalError.provider,
        model: finalError.model,
        retryable: finalError.retryable,
        attempts: [...attempts],
        retryAfterMs: finalError.retryAfterMs,
        cause: finalError
      });
    }
  );
}

export async function chatCompletion(request: GatewayRequest): Promise<GatewayResult> {
  return runGateway(request, false);
}

export async function streamChatCompletion(request: GatewayStreamRequest): Promise<GatewayResult> {
  return runGateway(request, true);
}
