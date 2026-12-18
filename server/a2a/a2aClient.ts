import { randomUUID } from "node:crypto";
import { AgentServiceError, callAgentService } from "../agentClient.js";

/**
 * A2A（Agent-to-Agent）最小客户端：把 Python Agent Service 暴露的「教研评审 Agent」
 * 当作远端 Agent 调用——先发现 Agent Card，再通过 JSON-RPC `message/send` 发送教案，
 * 读取 Task 状态与 Artifact。协议演示，不在课堂 / 教案主链路中。
 */
export type A2aAgentSkill = {
  id: string;
  name?: string;
  description?: string;
  tags?: string[];
};

export type A2aAgentCard = {
  protocolVersion: string;
  name: string;
  description?: string;
  url: string;
  preferredTransport?: string;
  version?: string;
  provider?: { organization?: string; url?: string };
  capabilities?: Record<string, unknown>;
  defaultInputModes?: string[];
  defaultOutputModes?: string[];
  skills?: A2aAgentSkill[];
};

export type A2aPart = {
  kind?: string;
  type?: string;
  text?: string;
  data?: unknown;
};

export type A2aMessage = {
  role: string;
  messageId?: string;
  contextId?: string;
  taskId?: string;
  parts: A2aPart[];
  metadata?: Record<string, unknown>;
};

export type A2aArtifact = {
  artifactId?: string;
  name?: string;
  description?: string;
  parts: A2aPart[];
};

export type A2aTask = {
  id: string;
  contextId?: string;
  kind?: string;
  status?: { state?: string; timestamp?: string; message?: A2aMessage };
  history?: A2aMessage[];
  artifacts?: A2aArtifact[];
  metadata?: Record<string, unknown>;
};

type A2aJsonRpcResponse<T> = {
  jsonrpc?: string;
  id?: string | number | null;
  result?: T;
  error?: { code?: number; message?: string; data?: unknown };
};

export type A2aTraceStep = {
  node?: string;
  ok?: boolean;
  latencyMs?: number;
  detail?: string;
};

export type A2aLessonReview = {
  critique: Record<string, unknown> | null;
  reportText: string;
  overallScore: number | null;
  source: string | null;
  provider: string | null;
  model: string | null;
  trace: Array<{ node: string; ok?: boolean; latencyMs?: number; detail?: string }>;
};

export function buildLessonReviewMessage(payload: {
  draft: Record<string, unknown>;
  lessonInput?: Record<string, unknown>;
}): A2aMessage {
  return {
    role: "user",
    messageId: `msg-${randomUUID()}`,
    parts: [
      {
        kind: "data",
        data: {
          skill: "lesson_review",
          lessonInput: payload.lessonInput ?? {},
          draft: payload.draft
        }
      }
    ]
  };
}

function unwrapRpc<T>(response: A2aJsonRpcResponse<T>, label: string): T {
  if (response?.error) {
    const code = response.error.code ?? "?";
    const message = response.error.message || "unknown error";
    throw new AgentServiceError(`A2A JSON-RPC 错误 ${code}: ${message}`);
  }
  if (response?.result === undefined) {
    throw new AgentServiceError(`A2A ${label} 响应缺少 result`);
  }
  return response.result;
}

export async function fetchAgentCard(
  options: { timeoutMs?: number } = {}
): Promise<{ card: A2aAgentCard; latencyMs: number }> {
  const startedAt = Date.now();
  const card = await callAgentService<A2aAgentCard>("/.well-known/agent-card.json", {
    timeoutMs: options.timeoutMs ?? Number(process.env.AGENT_A2A_DISCOVERY_TIMEOUT_MS || 5000)
  });
  if (!card || typeof card.name !== "string" || typeof card.url !== "string") {
    throw new AgentServiceError("A2A Agent Card 格式不正确");
  }
  return { card, latencyMs: Date.now() - startedAt };
}

export async function sendA2aLessonReview(
  payload: { draft: Record<string, unknown>; lessonInput?: Record<string, unknown> },
  options: { timeoutMs?: number } = {}
): Promise<{ task: A2aTask; latencyMs: number; rpcId: string }> {
  const rpcId = `req-${randomUUID()}`;
  const startedAt = Date.now();
  const response = await callAgentService<A2aJsonRpcResponse<A2aTask>>("/a2a", {
    method: "POST",
    body: {
      jsonrpc: "2.0",
      id: rpcId,
      method: "message/send",
      params: {
        message: buildLessonReviewMessage(payload),
        configuration: {
          acceptedOutputModes: ["application/json", "text/plain"],
          blocking: true
        }
      }
    },
    timeoutMs: options.timeoutMs ?? Number(process.env.AGENT_A2A_TIMEOUT_MS || 120000)
  });
  const task = unwrapRpc(response, "message/send");
  if (!task || task.kind !== "task" || typeof task.id !== "string") {
    throw new AgentServiceError("A2A message/send 未返回 Task");
  }
  return { task, latencyMs: Date.now() - startedAt, rpcId };
}

export function extractLessonReview(task: A2aTask): A2aLessonReview {
  let critique: Record<string, unknown> | null = null;
  let reportText = "";
  for (const artifact of task.artifacts ?? []) {
    for (const part of artifact.parts ?? []) {
      const kind = part.kind || part.type;
      if (
        kind === "data" &&
        part.data &&
        typeof part.data === "object" &&
        !Array.isArray(part.data)
      ) {
        critique = part.data as Record<string, unknown>;
      } else if (kind === "text" && typeof part.text === "string" && part.text.trim()) {
        reportText = part.text;
      }
    }
  }
  const metadata = (task.metadata ?? {}) as Record<string, unknown>;
  const rawScore = critique?.overallScore ?? metadata.overallScore;
  const overallScore =
    typeof rawScore === "number" && Number.isFinite(rawScore) ? rawScore : null;
  const source = typeof metadata.source === "string" ? metadata.source : null;
  const provider = typeof metadata.provider === "string" ? metadata.provider : null;
  const model = typeof metadata.model === "string" ? metadata.model : null;
  const trace: A2aLessonReview["trace"] = Array.isArray(metadata.trace)
    ? (metadata.trace as A2aTraceStep[])
        .filter(
          (step): step is A2aTraceStep & { node: string } =>
            Boolean(step) && typeof step.node === "string"
        )
        .map((step) => ({
          node: step.node,
          ok: step.ok,
          latencyMs: step.latencyMs,
          detail: step.detail
        }))
    : [];
  return { critique, reportText, overallScore, source, provider, model, trace };
}
