import { getCurrentUserId } from "./requestContext.js";

const DEFAULT_AGENT_SERVICE_URL = "http://127.0.0.1:8790";
const DEFAULT_STATUS_TIMEOUT_MS = 1500;

export type AgentRuntimeMode = "node" | "python";

export class AgentServiceError extends Error {
  constructor(
    message: string,
    readonly status?: number,
    readonly details?: unknown
  ) {
    super(message);
    this.name = "AgentServiceError";
  }
}

function describeError(error: unknown) {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error);
}

export function getAgentRuntimeMode(): AgentRuntimeMode {
  // 默认走 Python Agent Runtime；显式设置 AGENT_RUNTIME=node 可切回旧 TS 实现。
  // Python 服务不可用时，各调用点会自动回退到 Node 旧链。
  const configured = (process.env.AGENT_RUNTIME || "").trim().toLowerCase();
  return configured === "node" ? "node" : "python";
}

export function getAgentServiceUrl(): string {
  const configured = (process.env.AGENT_SERVICE_URL || DEFAULT_AGENT_SERVICE_URL).trim();
  return configured.replace(/\/+$/, "");
}

export type AgentRequestOptions = {
  method?: string;
  body?: unknown;
  timeoutMs?: number;
  signal?: AbortSignal;
  /** 记忆隔离用的匿名用户 id；不传时取当前请求上下文（AsyncLocalStorage）里的 userId。 */
  userId?: string;
};

export async function callAgentService<T>(
  path: string,
  options: AgentRequestOptions = {}
): Promise<T> {
  const normalizedPath = path.startsWith("/") ? path : `/${path}`;
  const timeoutMs = options.timeoutMs ?? Number(process.env.AGENT_SERVICE_TIMEOUT_MS || 15000);
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const signal = options.signal ? AbortSignal.any([options.signal, timeoutSignal]) : timeoutSignal;
  const hasBody = options.body !== undefined;
  const headers: Record<string, string> = {};
  if (hasBody) {
    headers["content-type"] = "application/json";
  }
  const userId = options.userId ?? getCurrentUserId();
  if (userId) {
    headers["x-user-id"] = userId;
  }

  let response: Response;
  try {
    response = await fetch(`${getAgentServiceUrl()}${normalizedPath}`, {
      method: options.method ?? (hasBody ? "POST" : "GET"),
      headers: Object.keys(headers).length ? headers : undefined,
      body: hasBody ? JSON.stringify(options.body) : undefined,
      signal
    });
  } catch (error) {
    throw new AgentServiceError(`agent-service unreachable: ${describeError(error)}`);
  }

  const rawText = await response.text().catch(() => "");
  let payload: unknown;
  if (rawText) {
    try {
      payload = JSON.parse(rawText);
    } catch {
      payload = rawText;
    }
  }

  if (!response.ok) {
    throw new AgentServiceError(
      `agent-service responded with ${response.status}`,
      response.status,
      payload
    );
  }

  return payload as T;
}

export type AgentHealth = {
  ok: boolean;
  service: string;
  version: string;
  langgraph?: string;
  runtimeDb?: string;
};

export type AgentServiceStatus = {
  configured: boolean;
  url: string;
  reachable: boolean;
  latencyMs: number;
  health: AgentHealth | null;
  error?: string;
};

export async function checkAgentServiceStatus(
  timeoutMs = Number(process.env.AGENT_SERVICE_STATUS_TIMEOUT_MS || DEFAULT_STATUS_TIMEOUT_MS)
): Promise<AgentServiceStatus> {
  const startedAt = Date.now();
  const url = getAgentServiceUrl();
  try {
    const health = await callAgentService<AgentHealth>("/health", { timeoutMs });
    return {
      configured: true,
      url,
      reachable: health?.ok === true,
      latencyMs: Date.now() - startedAt,
      health
    };
  } catch (error) {
    return {
      configured: true,
      url,
      reachable: false,
      latencyMs: Date.now() - startedAt,
      health: null,
      error: describeError(error)
    };
  }
}
