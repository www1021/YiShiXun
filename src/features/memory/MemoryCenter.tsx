import { useCallback, useEffect, useMemo, useState } from "react";
import { Brain, MessageCircleQuestion, RefreshCw, Trash2 } from "lucide-react";
import { memoryKindLabel, memoryNamespaceLabel } from "./labels";

type MemoryValue = {
  text?: string;
  kind?: string;
  confidence?: number;
  source?: string;
  reinforceCount?: number;
  createdAt?: number;
  updatedAt?: number;
};

type MemoryItem = {
  key: string;
  namespace: string[];
  value: MemoryValue;
  createdAt?: number | string;
  updatedAt?: number | string;
};

type MemoryOverview = {
  enabled: boolean;
  total: number;
  namespaces: Record<string, number>;
  items: MemoryItem[];
  vector?: {
    enabled: boolean;
    model?: string | null;
    embedded?: number;
  };
};

function namespaceQuery(namespace: string[]): string {
  const params = new URLSearchParams();
  for (const label of namespace) {
    params.append("namespace", label);
  }
  return params.toString();
}

function formatUpdatedAt(item: MemoryItem): string {
  const raw = item.value.updatedAt ?? item.updatedAt ?? item.createdAt;
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
    return new Date(raw).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit"
    });
  }
  if (typeof raw === "string" && raw.trim()) {
    return raw.slice(0, 16).replace("T", " ");
  }
  return "时间未知";
}

export function MemoryCenter({ onBackToChat }: { onBackToChat: () => void }) {
  const [overview, setOverview] = useState<MemoryOverview>();
  const [status, setStatus] = useState<string>();
  const [isLoading, setIsLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string>();
  const [pendingClear, setPendingClear] = useState<string | "all" | null>(null);

  const load = useCallback(async () => {
    setIsLoading(true);
    try {
      const response = await fetch("/api/memory");
      const payload = (await response.json().catch(() => undefined)) as
        | (MemoryOverview & { message?: string })
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "长期记忆加载失败。");
      }
      setOverview(payload || { enabled: true, total: 0, namespaces: {}, items: [] });
      setStatus(undefined);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "长期记忆加载失败。");
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const groups = useMemo(() => {
    const map = new Map<string, MemoryItem[]>();
    for (const item of overview?.items || []) {
      const label = (item.namespace || []).join("/");
      if (!map.has(label)) {
        map.set(label, []);
      }
      map.get(label)?.push(item);
    }
    return Array.from(map.entries()).map(([label, items]) => ({
      label,
      namespace: items[0]?.namespace || label.split("/"),
      items
    }));
  }, [overview]);

  async function deleteItem(item: MemoryItem) {
    const query = namespaceQuery(item.namespace || []);
    setBusyKey(item.key);
    try {
      const response = await fetch(
        `/api/memory/items/${encodeURIComponent(item.key)}?${query}`,
        { method: "DELETE" }
      );
      const payload = (await response.json().catch(() => undefined)) as
        | { deleted?: boolean; message?: string }
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "删除记忆失败。");
      }
      setStatus(payload?.deleted ? "已删除这条记忆。" : "这条记忆已不存在。");
      await load();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "删除记忆失败。");
    } finally {
      setBusyKey(undefined);
    }
  }

  async function clearMemories(target: string | "all") {
    setBusyKey(target === "all" ? "__all__" : `__group__${target}`);
    try {
      const query = target === "all" ? "" : `?${namespaceQuery(target.split("/"))}`;
      const response = await fetch(`/api/memory${query}`, { method: "DELETE" });
      const payload = (await response.json().catch(() => undefined)) as
        | { removed?: number; message?: string }
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "清空记忆失败。");
      }
      setStatus(
        target === "all"
          ? `已清空全部长期记忆（${payload?.removed ?? 0} 条）。`
          : `已清空「${memoryNamespaceLabel(target.split("/"))}」的 ${payload?.removed ?? 0} 条记忆。`
      );
      setPendingClear(null);
      await load();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "清空记忆失败。");
    } finally {
      setBusyKey(undefined);
    }
  }

  return (
    <section className="knowledge-center memory-center" aria-label="长期记忆管理">
      <header className="knowledge-page-header">
        <div>
          <span>Agent Memory</span>
          <h1>长期记忆</h1>
          <p>
            课堂中学生 Agent 的表现会跨会话沉淀为长期记忆，供后续课堂参考；你可以随时查看、单条删除或清空。
          </p>
        </div>
        <div className="memory-header-actions">
          <button type="button" onClick={() => void load()} disabled={isLoading}>
            <RefreshCw size={16} strokeWidth={2.2} />
            {isLoading ? "刷新中..." : "刷新"}
          </button>
          <button type="button" onClick={onBackToChat}>
            <MessageCircleQuestion size={17} strokeWidth={2.2} />
            回到对话
          </button>
        </div>
      </header>

      {status ? <p className="memory-status">{status}</p> : null}

      {overview && !overview.enabled ? (
        <div className="memory-empty">
          <Brain size={26} strokeWidth={1.9} />
          <strong>当前运行时未启用长期记忆</strong>
          <p>将 AGENT_RUNTIME 设为 python 后，课堂中沉淀的学生表现记忆会出现在这里。</p>
        </div>
      ) : overview && overview.total === 0 ? (
        <div className="memory-empty">
          <Brain size={26} strokeWidth={1.9} />
          <strong>还没有长期记忆</strong>
          <p>在虚拟课堂中完成一轮试讲后，学生 Agent 的表现会沉淀到这里，并在后续课堂被引用。</p>
        </div>
      ) : (
        <>
          <div className="memory-overview">
            <article className="memory-stat">
              <strong>{overview?.total ?? 0}</strong>
              <span>条长期记忆</span>
            </article>
            <article className="memory-stat">
              <strong>{groups.length}</strong>
              <span>个记忆分组</span>
            </article>
            <div className="memory-clear-all">
              {pendingClear === "all" ? (
                <>
                  <span>确认清空全部 {overview?.total ?? 0} 条记忆？</span>
                  <button
                    className="memory-danger-button"
                    type="button"
                    disabled={busyKey === "__all__"}
                    onClick={() => void clearMemories("all")}
                  >
                    确认清空
                  </button>
                  <button type="button" onClick={() => setPendingClear(null)}>
                    取消
                  </button>
                </>
              ) : (
                <button
                  className="memory-danger-button"
                  type="button"
                  onClick={() => setPendingClear("all")}
                >
                  <Trash2 size={15} strokeWidth={2.2} />
                  清空全部记忆
                </button>
              )}
            </div>
          </div>

          {overview?.vector ? (
            <p className="memory-vector-note">
              {overview.vector.enabled
                ? `向量召回已启用（${overview.vector.model || "bge-m3"}）：${overview.vector.embedded ?? 0}/${
                    overview.total
                  } 条已建索引${
                    (overview.vector.embedded ?? 0) < overview.total
                      ? "，未建索引的记忆会在下次召回时自动补齐"
                      : ""
                  }；召回按语义相似度与关键词混合排序。`
                : "向量召回未启用：当前按关键词重叠召回记忆。"}
            </p>
          ) : null}

          <div className="memory-groups">
            {groups.map((group) => (
              <section className="memory-group" key={group.label}>
                <header className="memory-group-header">
                  <div>
                    <strong>{memoryNamespaceLabel(group.namespace)}</strong>
                    <span>{group.items.length} 条</span>
                  </div>
                  {pendingClear === group.label ? (
                    <div className="memory-clear-all">
                      <span>确认清空该分组？</span>
                      <button
                        className="memory-danger-button"
                        type="button"
                        disabled={busyKey === `__group__${group.label}`}
                        onClick={() => void clearMemories(group.label)}
                      >
                        确认清空
                      </button>
                      <button type="button" onClick={() => setPendingClear(null)}>
                        取消
                      </button>
                    </div>
                  ) : (
                    <button
                      className="memory-clear-group"
                      type="button"
                      onClick={() => setPendingClear(group.label)}
                    >
                      清空该组
                    </button>
                  )}
                </header>
                <div className="memory-items">
                  {group.items.map((item) => (
                    <article className="memory-item" key={`${group.label}:${item.key}`}>
                      <div className="memory-item-body">
                        <p>{item.value.text || "（空记忆）"}</p>
                        <div className="memory-item-meta">
                          <span>{memoryKindLabel(item.value.kind)}</span>
                          {typeof item.value.confidence === "number" ? (
                            <span>置信度 {Math.round(item.value.confidence * 100)}%</span>
                          ) : null}
                          {item.value.reinforceCount ? (
                            <span>强化 {item.value.reinforceCount} 次</span>
                          ) : null}
                          <span>更新于 {formatUpdatedAt(item)}</span>
                        </div>
                      </div>
                      <button
                        className="memory-delete-button"
                        type="button"
                        aria-label={`删除记忆：${item.value.text || item.key}`}
                        title="删除这条记忆"
                        disabled={busyKey === item.key}
                        onClick={() => void deleteItem(item)}
                      >
                        <Trash2 size={15} strokeWidth={2.2} />
                      </button>
                    </article>
                  ))}
                </div>
              </section>
            ))}
          </div>
        </>
      )}
    </section>
  );
}
