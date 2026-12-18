import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  MessageCircleQuestion,
  RefreshCw
} from "lucide-react";
import { McpToolsPanel } from "./McpToolsPanel";

type AgentTraceStep = {
  index?: number;
  type?: "llm" | "tool" | string;
  ok?: boolean;
  latencyMs?: number;
  provider?: string;
  model?: string;
  textPreview?: string;
  toolCalls?: string[];
  toolName?: string;
  argumentsText?: string;
  argumentsValid?: boolean;
  resultPreview?: string;
  error?: string;
  usage?: { totalTokens?: number };
};

type AgentRun = {
  id: string;
  task: string;
  provider: string | null;
  model: string | null;
  ok: boolean;
  stoppedBy: string;
  stepCount: number;
  toolCallCount: number;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  latencyMs: number;
  error: string | null;
  trace: AgentTraceStep[];
  createdAt: string;
};

type AgentRunsPayload = {
  runs?: AgentRun[];
  message?: string;
};

const TASK_LABELS: Record<string, string> = {
  "classroom.turn": "课堂回合 · Python",
  "classroom.orchestrator": "课堂调度 · Node",
  "lesson.workflow.generate": "备课生成 · Python",
  "lesson.workflow.refine": "备课优化 · Python",
  "a2a.lesson_review": "A2A 教研评审 · Python"
};

const TASK_FILTERS: Array<{ key: string; label: string; match: (task: string) => boolean }> = [
  { key: "all", label: "全部", match: () => true },
  { key: "classroom.turn", label: "课堂回合", match: (task) => task === "classroom.turn" },
  {
    key: "classroom.orchestrator",
    label: "课堂调度",
    match: (task) => task === "classroom.orchestrator"
  },
  { key: "lesson", label: "备课工作流", match: (task) => task.startsWith("lesson.workflow") },
  { key: "a2a", label: "A2A 协作", match: (task) => task === "a2a.lesson_review" }
];

const STOPPED_BY_LABELS: Record<string, string> = {
  completed: "正常完成",
  final_answer: "模型给出最终回答",
  quality_met: "评审达标",
  max_revisions: "达到修订轮次上限",
  max_steps: "达到最大步数",
  llm_unavailable: "模型不可用",
  error: "运行失败",
  aborted: "已中止"
};

function taskLabel(task: string): string {
  return TASK_LABELS[task] || task;
}

function stoppedByLabel(value: string): string {
  return STOPPED_BY_LABELS[value] || value || "未知";
}

function formatTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value || "时间未知";
  }
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit"
  });
}

function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) {
    return "0ms";
  }
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

function formatNumber(value: number): string {
  return Number.isFinite(value) ? value.toLocaleString("zh-CN") : "0";
}

function stepTitle(step: AgentTraceStep): string {
  if (step.toolName) {
    return `工具 · ${step.toolName}`;
  }
  if (step.type === "tool") {
    return "检索";
  }
  const model = [step.provider, step.model].filter(Boolean).join(" / ");
  return model ? `模型 · ${model}` : "模型";
}

export function AgentRunsPage({ onBackToChat }: { onBackToChat: () => void }) {
  const [runs, setRuns] = useState<AgentRun[]>([]);
  const [status, setStatus] = useState<string>();
  const [isLoading, setIsLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [filterKey, setFilterKey] = useState("all");
  const [expandedId, setExpandedId] = useState<string>();
  const [view, setView] = useState<"runs" | "mcp">("runs");
  const [mcpRefreshTick, setMcpRefreshTick] = useState(0);

  const load = useCallback(async () => {
    setIsLoading(true);
    try {
      const response = await fetch("/api/ai/agent-runs?limit=50");
      const payload = (await response.json().catch(() => undefined)) as
        | AgentRunsPayload
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "运行记录加载失败。");
      }
      const nextRuns = Array.isArray(payload?.runs) ? payload.runs : [];
      setRuns(nextRuns);
      setExpandedId((current) => {
        if (current && nextRuns.some((run) => run.id === current)) {
          return current;
        }
        return nextRuns[0]?.id;
      });
      setStatus(undefined);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "运行记录加载失败。");
    } finally {
      setLoaded(true);
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const activeFilter = TASK_FILTERS.find((item) => item.key === filterKey) || TASK_FILTERS[0];
  const filteredRuns = useMemo(
    () => runs.filter((run) => activeFilter.match(run.task)),
    [runs, activeFilter]
  );

  const stats = useMemo(() => {
    const total = filteredRuns.length;
    const okCount = filteredRuns.filter((run) => run.ok).length;
    const latencySum = filteredRuns.reduce((sum, run) => sum + (run.latencyMs || 0), 0);
    const toolCalls = filteredRuns.reduce((sum, run) => sum + (run.toolCallCount || 0), 0);
    const tokens = filteredRuns.reduce((sum, run) => sum + (run.totalTokens || 0), 0);
    const selfCorrections = filteredRuns.reduce(
      (sum, run) =>
        sum + (run.trace || []).filter((step) => step.argumentsValid === false).length,
      0
    );
    return {
      total,
      okCount,
      successRate: total ? Math.round((okCount / total) * 100) : 0,
      avgLatency: total ? latencySum / total : 0,
      toolCalls,
      tokens,
      selfCorrections
    };
  }, [filteredRuns]);

  return (
    <section className="knowledge-center runs-center" aria-label="Agent 运行诊断">
      <header className="knowledge-page-header">
        <div>
          <span>Agent Runtime Diagnostics</span>
          <h1>运行诊断</h1>
          <p>
            每次课堂回合、课堂调度、备课工作流与 A2A 教研评审都会留下一条运行记录：节点轨迹、检索与工具调用、参数校验、耗时与 token；同时可查看 Python Agent 接入的内置与第三方 MCP 服务器及工具，并直接试调用。
          </p>
        </div>
        <div className="memory-header-actions">
          <button
            type="button"
            onClick={() =>
              view === "runs" ? void load() : setMcpRefreshTick((tick) => tick + 1)
            }
            disabled={view === "runs" && isLoading}
          >
            <RefreshCw size={16} strokeWidth={2.2} />
            {view === "runs" && isLoading ? "刷新中..." : "刷新"}
          </button>
          <button type="button" onClick={onBackToChat}>
            <MessageCircleQuestion size={17} strokeWidth={2.2} />
            回到对话
          </button>
        </div>
      </header>

      <div className="runs-filters runs-view-tabs" role="tablist" aria-label="运行诊断视图">
        <button
          type="button"
          role="tab"
          aria-selected={view === "runs"}
          className={`runs-filter ${view === "runs" ? "runs-filter-active" : ""}`}
          onClick={() => setView("runs")}
        >
          运行记录
          <span>{runs.length}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={view === "mcp"}
          className={`runs-filter ${view === "mcp" ? "runs-filter-active" : ""}`}
          onClick={() => setView("mcp")}
        >
          MCP 工具
        </button>
      </div>

      {view === "runs" ? (
        <>
      {status ? <p className="memory-status">{status}</p> : null}

      {loaded && !status && runs.length === 0 ? (
        <div className="memory-empty">
          <Activity size={26} strokeWidth={1.9} />
          <strong>还没有 Agent 运行记录</strong>
          <p>
            在虚拟课堂完成一轮教师发言，或生成 / 优化一份教案后，这里会出现每次运行的节点轨迹、工具调用与耗时。
          </p>
        </div>
      ) : (
        <>
          <div className="runs-overview">
            <article className="memory-stat">
              <strong>{stats.total}</strong>
              <span>次运行</span>
            </article>
            <article className="memory-stat">
              <strong>{stats.total ? `${stats.successRate}%` : "—"}</strong>
              <span>成功率</span>
            </article>
            <article className="memory-stat">
              <strong>{stats.total ? formatDuration(stats.avgLatency) : "—"}</strong>
              <span>平均耗时</span>
            </article>
            <article className="memory-stat">
              <strong>{stats.toolCalls}</strong>
              <span>工具调用</span>
            </article>
            <article className="memory-stat">
              <strong>{stats.selfCorrections}</strong>
              <span>参数校验失败步骤</span>
            </article>
            <article className="memory-stat">
              <strong>{stats.tokens > 0 ? formatNumber(stats.tokens) : "—"}</strong>
              <span>Token 用量</span>
            </article>
          </div>

          <div className="runs-filters" role="tablist" aria-label="按任务筛选运行记录">
            {TASK_FILTERS.map((filter) => {
              const count = runs.filter((run) => filter.match(run.task)).length;
              const isActive = filter.key === activeFilter.key;
              return (
                <button
                  key={filter.key}
                  type="button"
                  role="tab"
                  aria-selected={isActive}
                  className={`runs-filter ${isActive ? "runs-filter-active" : ""}`}
                  onClick={() => setFilterKey(filter.key)}
                >
                  {filter.label}
                  <span>{count}</span>
                </button>
              );
            })}
            <span className="runs-token-note">本地 Ollama 不返回 token 用量时显示「—」</span>
          </div>

          {filteredRuns.length === 0 ? (
            <div className="memory-empty">
              <Activity size={26} strokeWidth={1.9} />
              <strong>该类型下还没有运行记录</strong>
              <p>切换筛选条件，或先去发起一次对应任务。</p>
            </div>
          ) : (
            <div className="runs-list">
              {filteredRuns.map((run) => {
                const isExpanded = expandedId === run.id;
                return (
                  <article
                    className={`runs-card ${run.ok ? "" : "runs-card-failed"}`}
                    key={run.id}
                  >
                    <header className="runs-card-head">
                      <div className="runs-card-main">
                        <span
                          className={`runs-status-dot ${run.ok ? "runs-ok" : "runs-fail"}`}
                          aria-hidden="true"
                        />
                        <div className="runs-card-title">
                          <strong>{taskLabel(run.task)}</strong>
                          <span>
                            {formatTime(run.createdAt)} ·{" "}
                            {run.provider && run.model
                              ? `${run.provider} / ${run.model}`
                              : "未记录模型"}
                          </span>
                        </div>
                      </div>
                      <div className="runs-card-metrics">
                        <span
                          className={`runs-badge ${run.ok ? "runs-badge-ok" : "runs-badge-fail"}`}
                        >
                          {run.ok ? "成功" : "失败"}
                        </span>
                        <span>耗时 {formatDuration(run.latencyMs)}</span>
                        <span>步数 {run.stepCount}</span>
                        <span>工具 {run.toolCallCount}</span>
                        <span>
                          Token {run.totalTokens > 0 ? formatNumber(run.totalTokens) : "—"}
                        </span>
                        <span>{stoppedByLabel(run.stoppedBy)}</span>
                        <button
                          className="runs-expand"
                          type="button"
                          aria-expanded={isExpanded}
                          onClick={() => setExpandedId(isExpanded ? undefined : run.id)}
                        >
                          {isExpanded ? (
                            <ChevronUp size={15} strokeWidth={2.2} />
                          ) : (
                            <ChevronDown size={15} strokeWidth={2.2} />
                          )}
                          {isExpanded ? "收起轨迹" : "查看轨迹"}
                        </button>
                      </div>
                    </header>

                    {run.error ? (
                      <p className="runs-error">
                        <CircleAlert size={14} strokeWidth={2.2} />
                        {run.error}
                      </p>
                    ) : null}

                    {isExpanded ? (
                      run.trace.length ? (
                        <ol className="runs-trace">
                          {run.trace.map((step, index) => (
                            <li
                              key={`${run.id}:${step.index ?? index}`}
                              className={step.ok === false ? "runs-step-failed" : undefined}
                            >
                              <span className="runs-step-index">#{step.index ?? index}</span>
                              <span
                                className={`runs-step-type ${
                                  step.type === "tool" ? "runs-step-tool" : "runs-step-llm"
                                }`}
                              >
                                {step.type === "tool" ? "工具" : "模型"}
                              </span>
                              <span className="runs-step-status" aria-hidden="true">
                                {step.ok === false ? (
                                  <CircleAlert size={14} strokeWidth={2.2} />
                                ) : (
                                  <CheckCircle2 size={14} strokeWidth={2.2} />
                                )}
                              </span>
                              <div className="runs-step-body">
                                <div className="runs-step-title">
                                  <strong>{stepTitle(step)}</strong>
                                  {step.argumentsValid === false ? (
                                    <em>参数校验未通过</em>
                                  ) : null}
                                  <span>{formatDuration(Number(step.latencyMs) || 0)}</span>
                                </div>
                                {step.toolCalls?.length ? (
                                  <p className="runs-step-detail">
                                    发起工具：{step.toolCalls.join("、")}
                                  </p>
                                ) : null}
                                {step.argumentsText ? (
                                  <p className="runs-step-detail">
                                    参数：{step.argumentsText}
                                  </p>
                                ) : null}
                                {step.resultPreview ? (
                                  <p className="runs-step-detail">{step.resultPreview}</p>
                                ) : step.textPreview ? (
                                  <p className="runs-step-detail">{step.textPreview}</p>
                                ) : null}
                                {step.error ? (
                                  <p className="runs-step-detail runs-step-error">{step.error}</p>
                                ) : null}
                              </div>
                            </li>
                          ))}
                        </ol>
                      ) : (
                        <p className="runs-no-trace">这条运行没有记录节点轨迹。</p>
                      )
                    ) : null}
                  </article>
                );
              })}
            </div>
          )}
        </>
      )}
        </>
      ) : (
        <McpToolsPanel refreshTick={mcpRefreshTick} />
      )}
    </section>
  );
}
