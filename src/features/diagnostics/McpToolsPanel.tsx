import { useCallback, useEffect, useState } from "react";
import {
  Boxes,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  Play,
  RefreshCw
} from "lucide-react";

type McpToolSchema = {
  type?: string;
  properties?: Record<string, { type?: string; description?: string }>;
  required?: string[];
} | null;

type McpTool = {
  name: string;
  description?: string;
  inputSchema?: McpToolSchema;
  server?: string;
  serverName?: string;
};

type McpServer = {
  id: string;
  name: string;
  transport: string;
  description?: string;
  builtin?: boolean;
  enabled?: boolean;
  target?: string;
  status: string;
  toolCount: number;
  tools: McpTool[];
  error?: string | null;
  latencyMs?: number;
};

type ServersPayload = {
  enabled?: boolean;
  servers?: McpServer[];
  message?: string;
};

type ToolCallResult = {
  isError?: boolean;
  content?: Array<{ type?: string; text?: string }>;
  structuredContent?: unknown;
};

type CallState = {
  loading: boolean;
  result?: ToolCallResult;
  error?: string;
  server?: string;
  name?: string;
};

type ActiveTool = {
  key: string;
  serverId: string;
  serverName: string;
  toolName: string;
};

const TRANSPORT_LABELS: Record<string, string> = {
  http: "Streamable HTTP",
  stdio: "stdio 子进程"
};

const STATUS_LABELS: Record<string, string> = {
  ok: "已连接",
  error: "不可用",
  disabled: "已禁用"
};

function buildArgumentTemplate(tool: McpTool): Record<string, unknown> {
  const schema = tool.inputSchema || {};
  const properties = schema.properties || {};
  const required = Array.isArray(schema.required) ? schema.required : [];
  const template: Record<string, unknown> = {};
  for (const field of required) {
    const definition = properties[field] || {};
    if (definition.type === "number" || definition.type === "integer") {
      template[field] = 0;
    } else if (definition.type === "boolean") {
      template[field] = false;
    } else if (definition.type === "array") {
      template[field] = [];
    } else if (definition.type === "object") {
      template[field] = {};
    } else {
      template[field] = "";
    }
  }
  return template;
}

function formatResultText(result?: ToolCallResult): string {
  if (!result) {
    return "";
  }
  const texts = (result.content || [])
    .map((item) => item.text)
    .filter((text): text is string => Boolean(text));
  if (texts.length) {
    return texts.join("\n");
  }
  if (result.structuredContent !== undefined && result.structuredContent !== null) {
    return JSON.stringify(result.structuredContent, null, 2);
  }
  return "（工具没有返回文本内容）";
}

export function McpToolsPanel({ refreshTick }: { refreshTick?: number }) {
  const [servers, setServers] = useState<McpServer[]>([]);
  const [enabled, setEnabled] = useState(true);
  const [status, setStatus] = useState<string>();
  const [isLoading, setIsLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [expandedServerId, setExpandedServerId] = useState<string>();
  const [activeTool, setActiveTool] = useState<ActiveTool>();
  const [argsText, setArgsText] = useState("{}");
  const [callState, setCallState] = useState<CallState>();

  const load = useCallback(async (fresh = false) => {
    setIsLoading(true);
    try {
      const response = await fetch(`/api/mcp/servers${fresh ? "?fresh=1" : ""}`);
      const payload = (await response.json().catch(() => undefined)) as ServersPayload | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "MCP 服务器加载失败。");
      }
      setEnabled(payload?.enabled !== false);
      const nextServers = Array.isArray(payload?.servers) ? payload.servers : [];
      setServers(nextServers);
      setExpandedServerId((current) => {
        if (current && nextServers.some((server) => server.id === current)) {
          return current;
        }
        return nextServers[0]?.id;
      });
      setStatus(undefined);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "MCP 服务器加载失败。");
    } finally {
      setLoaded(true);
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load, refreshTick]);

  const toggleTool = (server: McpServer, tool: McpTool) => {
    const key = `${server.id}:${tool.name}`;
    if (activeTool?.key === key) {
      setActiveTool(undefined);
      setCallState(undefined);
      return;
    }
    setActiveTool({
      key,
      serverId: server.id,
      serverName: server.name,
      toolName: tool.name
    });
    setArgsText(JSON.stringify(buildArgumentTemplate(tool), null, 2));
    setCallState(undefined);
  };

  const callTool = async () => {
    if (!activeTool) {
      return;
    }
    let parsedArguments: Record<string, unknown>;
    try {
      const value = JSON.parse(argsText || "{}");
      if (!value || typeof value !== "object" || Array.isArray(value)) {
        throw new Error("参数必须是 JSON 对象");
      }
      parsedArguments = value as Record<string, unknown>;
    } catch (error) {
      setCallState({
        loading: false,
        error: `参数不是合法 JSON 对象：${error instanceof Error ? error.message : String(error)}`
      });
      return;
    }
    setCallState({ loading: true });
    try {
      const response = await fetch("/api/mcp/call", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          server: activeTool.serverId,
          name: activeTool.toolName,
          arguments: parsedArguments
        })
      });
      const payload = (await response.json().catch(() => undefined)) as
        | { server?: string; name?: string; result?: ToolCallResult; message?: string }
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "MCP 工具调用失败。");
      }
      setCallState({
        loading: false,
        result: payload?.result,
        server: payload?.server || activeTool.serverId,
        name: payload?.name || activeTool.toolName
      });
    } catch (error) {
      setCallState({
        loading: false,
        error: error instanceof Error ? error.message : "MCP 工具调用失败。"
      });
    }
  };

  return (
    <div className="mcp-panel">
      <div className="mcp-toolbar">
        <div>
          <strong>MCP 服务器与工具</strong>
          <p>
            Python Agent 作为标准 MCP 客户端接入内置 Node 工具与第三方 MCP 服务器（默认只读挂载
            <code>agent-service/data/mcp-files</code> 示例教研资料目录）。这里可以查看每台服务器暴露的工具，并直接试调用。
          </p>
        </div>
        <button
          className="runs-expand"
          type="button"
          onClick={() => void load(true)}
          disabled={isLoading}
        >
          <RefreshCw size={14} strokeWidth={2.2} />
          {isLoading ? "探测中..." : "重新探测"}
        </button>
      </div>

      {status ? <p className="memory-status">{status}</p> : null}

      {loaded && !status && !enabled ? (
        <div className="memory-empty">
          <Boxes size={26} strokeWidth={1.9} />
          <strong>MCP 工具仅在 Python Agent Runtime 下启用</strong>
          <p>设置 AGENT_RUNTIME=python 并启动 agent-service 后，这里会列出内置与第三方 MCP 服务器。</p>
        </div>
      ) : null}

      {loaded && !status && enabled && servers.length === 0 ? (
        <div className="memory-empty">
          <Boxes size={26} strokeWidth={1.9} />
          <strong>没有可用的 MCP 服务器</strong>
          <p>请检查 agent-service 的 MCP 配置（AGENT_MCP_SERVERS / AGENT_MCP_FILESYSTEM_ENABLED）。</p>
        </div>
      ) : null}

      <div className="mcp-server-list">
        {servers.map((server) => {
          const isExpanded = expandedServerId === server.id;
          const isOk = server.status === "ok";
          return (
            <article
              className={`mcp-server-card ${isOk ? "" : "mcp-server-card-unavailable"}`}
              key={server.id}
            >
              <header className="mcp-server-head">
                <div className="mcp-server-main">
                  <span
                    className={`mcp-status-dot ${
                      isOk
                        ? "mcp-status-ok"
                        : server.status === "disabled"
                          ? "mcp-status-disabled"
                          : "mcp-status-error"
                    }`}
                    aria-hidden="true"
                  />
                  <div className="mcp-server-title">
                    <strong>{server.name}</strong>
                    <span>
                      {server.id} · {TRANSPORT_LABELS[server.transport] || server.transport} ·{" "}
                      {STATUS_LABELS[server.status] || server.status}
                      {server.toolCount > 0 ? ` · ${server.toolCount} 个工具` : ""}
                      {typeof server.latencyMs === "number" && server.latencyMs > 0
                        ? ` · 探测 ${server.latencyMs}ms`
                        : ""}
                    </span>
                  </div>
                </div>
                <div className="runs-card-metrics">
                  <span className={`runs-badge ${server.builtin ? "mcp-badge-builtin" : "mcp-badge-third"}`}>
                    {server.builtin ? "内置" : "第三方"}
                  </span>
                  <button
                    className="runs-expand"
                    type="button"
                    aria-expanded={isExpanded}
                    onClick={() => setExpandedServerId(isExpanded ? undefined : server.id)}
                  >
                    {isExpanded ? (
                      <ChevronUp size={15} strokeWidth={2.2} />
                    ) : (
                      <ChevronDown size={15} strokeWidth={2.2} />
                    )}
                    {isExpanded ? "收起工具" : `查看工具 (${server.toolCount})`}
                  </button>
                </div>
              </header>

              {server.description ? <p className="mcp-server-desc">{server.description}</p> : null}
              {server.target ? (
                <p className="mcp-server-target">
                  <span>挂载 / 端点</span>
                  <code>{server.target}</code>
                </p>
              ) : null}

              {server.error ? (
                <p className="runs-error">
                  <CircleAlert size={14} strokeWidth={2.2} />
                  {server.error}
                </p>
              ) : null}

              {isExpanded && server.tools.length ? (
                <ul className="mcp-tool-list">
                  {server.tools.map((tool) => {
                    const toolKey = `${server.id}:${tool.name}`;
                    const isToolOpen = activeTool?.key === toolKey;
                    return (
                      <li key={toolKey} className={isToolOpen ? "mcp-tool-open" : undefined}>
                        <button
                          className="mcp-tool-row"
                          type="button"
                          aria-expanded={isToolOpen}
                          onClick={() => toggleTool(server, tool)}
                        >
                          <span className="mcp-tool-name">{tool.name}</span>
                          <span className="mcp-tool-desc">{tool.description || "（无描述）"}</span>
                          {isToolOpen ? (
                            <ChevronUp size={15} strokeWidth={2.2} />
                          ) : (
                            <ChevronDown size={15} strokeWidth={2.2} />
                          )}
                        </button>
                        {isToolOpen ? (
                          <div className="mcp-tool-call">
                            <label htmlFor={`mcp-args-${toolKey}`}>调用参数（JSON）</label>
                            <textarea
                              id={`mcp-args-${toolKey}`}
                              className="mcp-args-input"
                              value={argsText}
                              spellCheck={false}
                              rows={4}
                              onChange={(event) => setArgsText(event.target.value)}
                            />
                            <div className="mcp-tool-actions">
                              <button
                                className="mcp-call-button"
                                type="button"
                                onClick={() => void callTool()}
                                disabled={callState?.loading}
                              >
                                <Play size={14} strokeWidth={2.2} />
                                {callState?.loading ? "调用中..." : `调用 ${tool.name}`}
                              </button>
                              <span className="mcp-call-hint">
                                经由 {activeTool?.serverName} 的 MCP 协议执行，不消耗模型 token
                              </span>
                            </div>
                            {callState?.error ? (
                              <p className="runs-error">
                                <CircleAlert size={14} strokeWidth={2.2} />
                                {callState.error}
                              </p>
                            ) : null}
                            {callState?.result ? (
                              <div
                                className={`mcp-result ${
                                  callState.result.isError ? "mcp-result-error" : ""
                                }`}
                              >
                                <div className="mcp-result-head">
                                  {callState.result.isError ? (
                                    <CircleAlert size={14} strokeWidth={2.2} />
                                  ) : (
                                    <CheckCircle2 size={14} strokeWidth={2.2} />
                                  )}
                                  <strong>
                                    {callState.server} / {callState.name}
                                  </strong>
                                  <span>{callState.result.isError ? "返回错误" : "调用成功"}</span>
                                </div>
                                <pre>{formatResultText(callState.result)}</pre>
                              </div>
                            ) : null}
                          </div>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              ) : null}

              {isExpanded && !server.tools.length && isOk ? (
                <p className="runs-no-trace">这台服务器没有暴露工具。</p>
              ) : null}
            </article>
          );
        })}
      </div>
    </div>
  );
}
