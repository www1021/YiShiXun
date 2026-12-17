import type { AgentTraceStep } from "./toolLoop.js";

/**
 * Python Agent Runtime 的节点 trace（retrieve / orchestrate / student_actor / critic / revise …）
 * 映射为 Node 侧统一轨迹结构，供 `/api/ai/agent-runs` 与运行诊断页展示。
 */
export type PythonTraceStepLike = {
  node: string;
  ok?: boolean;
  latencyMs?: number;
  detail?: string;
};

export function pythonTraceToAgentSteps(
  steps: PythonTraceStepLike[] | undefined,
  options: { provider?: string; model?: string } = {}
): AgentTraceStep[] {
  if (!Array.isArray(steps)) {
    return [];
  }
  return steps.map((step, index) => {
    const latency = Number(step?.latencyMs);
    const node = String(step?.node || "step");
    return {
      index,
      type: node === "retrieve" ? "tool" : "llm",
      ok: step?.ok !== false,
      latencyMs: Number.isFinite(latency) ? latency : 0,
      provider: options.provider,
      model: options.model,
      toolName: node === "retrieve" ? "rag_search" : undefined,
      resultPreview: step?.detail ? `${node}: ${step.detail}`.slice(0, 200) : node
    };
  });
}
