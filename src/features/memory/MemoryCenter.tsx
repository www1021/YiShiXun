import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Brain,
  Check,
  MessageCircleQuestion,
  Pencil,
  Plus,
  RefreshCw,
  Sparkles,
  Trash2,
  X
} from "lucide-react";
import {
  isUserMemoryNamespace,
  memoryKindLabel,
  memoryNamespaceLabel,
  memorySourceLabel
} from "./labels";

type MemoryValue = {
  text?: string;
  kind?: string;
  confidence?: number;
  source?: string;
  reinforceCount?: number;
  useCount?: number;
  lastUsedAt?: number;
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

type MemoryProfile = {
  content: string;
  source: string;
  updatedAt: number;
  exists: boolean;
};

type MemoryOverview = {
  enabled: boolean;
  total: number;
  namespaces: Record<string, number>;
  kinds?: Record<string, number>;
  items: MemoryItem[];
  settings?: { enabled: boolean };
  profile?: MemoryProfile;
  vector?: {
    enabled: boolean;
    model?: string | null;
    embedded?: number;
  };
};

const USER_KIND_OPTIONS = [
  { value: "preference", label: "教学偏好" },
  { value: "fact", label: "个人信息" },
  { value: "note", label: "备注" }
];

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

function itemTimestamp(item: MemoryItem): number {
  const raw = item.value.updatedAt ?? item.updatedAt ?? item.createdAt;
  if (typeof raw === "number" && Number.isFinite(raw)) {
    return raw;
  }
  if (typeof raw === "string") {
    const parsed = Date.parse(raw);
    return Number.isFinite(parsed) ? parsed : 0;
  }
  return 0;
}

function profileSourceLabel(source?: string): string {
  switch (source) {
    case "manual":
      return "手动编辑";
    case "llm":
      return "自动生成";
    case "auto":
      return "自动生成";
    case "fallback":
      return "自动整理";
    case "derived":
      return "由记忆自动整理";
    default:
      return "暂无画像";
  }
}

export function MemoryCenter({ onBackToChat }: { onBackToChat: () => void }) {
  const [overview, setOverview] = useState<MemoryOverview>();
  const [status, setStatus] = useState<string>();
  const [isLoading, setIsLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string>();
  const [pendingClear, setPendingClear] = useState<string | "all" | null>(null);

  const [togglingEnabled, setTogglingEnabled] = useState(false);
  const [editingProfile, setEditingProfile] = useState(false);
  const [profileDraft, setProfileDraft] = useState("");
  const [savingProfile, setSavingProfile] = useState(false);
  const [refreshingProfile, setRefreshingProfile] = useState(false);

  const [newText, setNewText] = useState("");
  const [newKind, setNewKind] = useState("preference");
  const [adding, setAdding] = useState(false);

  const [editingKey, setEditingKey] = useState<string>();
  const [editText, setEditText] = useState("");
  const [editKind, setEditKind] = useState("note");
  const [savingEdit, setSavingEdit] = useState(false);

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
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "长期记忆加载失败。");
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const runtimeEnabled = overview?.enabled !== false;
  const memoryEnabled = overview?.settings?.enabled !== false;

  const groups = useMemo(() => {
    const map = new Map<string, MemoryItem[]>();
    for (const item of overview?.items || []) {
      const label = (item.namespace || []).join("/");
      if (!map.has(label)) {
        map.set(label, []);
      }
      map.get(label)?.push(item);
    }
    return Array.from(map.entries())
      .map(([label, items]) => ({
        label,
        namespace: items[0]?.namespace || label.split("/"),
        isUser: isUserMemoryNamespace(items[0]?.namespace || label.split("/")),
        items: items.slice().sort((a, b) => itemTimestamp(b) - itemTimestamp(a))
      }))
      .sort((a, b) => Number(b.isUser) - Number(a.isUser));
  }, [overview]);

  async function toggleEnabled() {
    if (togglingEnabled) {
      return;
    }
    const next = !memoryEnabled;
    setTogglingEnabled(true);
    try {
      const response = await fetch("/api/memory/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: next })
      });
      const payload = (await response.json().catch(() => undefined)) as
        | { enabled?: boolean; message?: string }
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "更新记忆开关失败。");
      }
      setStatus(
        next
          ? "长期记忆已开启：会在对话中自动记住你的偏好与信息，并在对话、教案、课堂、说课中参考。"
          : "长期记忆已关闭：不再新增或引用记忆，已有记忆仍然保留。"
      );
      await load();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "更新记忆开关失败。");
    } finally {
      setTogglingEnabled(false);
    }
  }

  function startEditProfile() {
    setProfileDraft(overview?.profile?.content || "");
    setEditingProfile(true);
  }

  async function saveProfile() {
    setSavingProfile(true);
    try {
      const response = await fetch("/api/memory/profile", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: profileDraft })
      });
      const payload = (await response.json().catch(() => undefined)) as
        | (MemoryProfile & { message?: string })
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "保存用户画像失败。");
      }
      setEditingProfile(false);
      setStatus(payload?.content ? "用户画像已保存（手动编辑后不会被自动生成覆盖）。" : "用户画像已清空。");
      await load();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "保存用户画像失败。");
    } finally {
      setSavingProfile(false);
    }
  }

  async function refreshProfile() {
    setRefreshingProfile(true);
    try {
      const response = await fetch("/api/memory/profile/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force: true })
      });
      const payload = (await response.json().catch(() => undefined)) as
        | (MemoryProfile & { message?: string })
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "生成用户画像失败。");
      }
      setEditingProfile(false);
      setStatus(payload?.content ? "已根据当前记忆重新生成用户画像。" : "还没有足够的记忆，暂时无法生成画像。");
      await load();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "生成用户画像失败。");
    } finally {
      setRefreshingProfile(false);
    }
  }

  async function addMemory() {
    const text = newText.trim();
    if (text.length < 4 || adding) {
      return;
    }
    setAdding(true);
    try {
      const response = await fetch("/api/memory/items", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, kind: newKind })
      });
      const payload = (await response.json().catch(() => undefined)) as
        | { stored?: boolean; duplicate?: boolean; message?: string }
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "保存记忆失败。");
      }
      setNewText("");
      setStatus(
        payload?.stored
          ? "已添加到我的记忆，并会在对话、教案、课堂与说课中被参考。"
          : "这条记忆已经存在。"
      );
      await load();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "保存记忆失败。");
    } finally {
      setAdding(false);
    }
  }

  function startEditItem(item: MemoryItem) {
    setEditingKey(item.key);
    setEditText(item.value.text || "");
    setEditKind(item.value.kind || "note");
  }

  async function saveEditItem(item: MemoryItem) {
    const text = editText.trim();
    if (text.length < 4) {
      setStatus("记忆内容至少需要 4 个字符。");
      return;
    }
    setSavingEdit(true);
    try {
      const response = await fetch(`/api/memory/items/${encodeURIComponent(item.key)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ namespace: item.namespace || [], text, kind: editKind })
      });
      const payload = (await response.json().catch(() => undefined)) as
        | { updated?: boolean; message?: string }
        | undefined;
      if (!response.ok) {
        throw new Error(payload?.message || "更新记忆失败。");
      }
      setEditingKey(undefined);
      setStatus("记忆已更新。");
      await load();
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "更新记忆失败。");
    } finally {
      setSavingEdit(false);
    }
  }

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
      if (editingKey === item.key) {
        setEditingKey(undefined);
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

  const profile = overview?.profile;

  return (
    <section className="knowledge-center memory-center" aria-label="长期记忆管理">
      <header className="knowledge-page-header">
        <div>
          <span>Agent Memory</span>
          <h1>长期记忆</h1>
          <p>
            我会从对话中自动记住你的教学偏好与个人信息，也会记住你明确说「记住…」的内容；你可以随时查看、编辑、删除，或关闭记忆。
          </p>
        </div>
        <div className="memory-header-actions">
          <button
            type="button"
            onClick={() => {
              setStatus(undefined);
              void load();
            }}
            disabled={isLoading}
          >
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

      {overview && !runtimeEnabled ? (
        <div className="memory-empty">
          <Brain size={26} strokeWidth={1.9} />
          <strong>当前运行时未启用长期记忆</strong>
          <p>将 AGENT_RUNTIME 设为 python 后，就可以使用用户记忆与画像。</p>
        </div>
      ) : (
        <>
          <section className="memory-toggle-card" aria-label="记忆开关">
            <div className="memory-toggle-text">
              <strong>长期记忆</strong>
              <p>
                {memoryEnabled
                  ? "已开启：自动从对话中提炼你的偏好与信息，并注入主对话、教案生成、虚拟课堂与说课训练。"
                  : "已关闭：不会新增或引用记忆，已有记忆仍会保留，随时可以重新开启。"}
              </p>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={memoryEnabled}
              aria-label="长期记忆开关"
              className={`memory-switch${memoryEnabled ? " is-on" : ""}`}
              disabled={togglingEnabled || isLoading}
              onClick={() => void toggleEnabled()}
            >
              <span />
            </button>
          </section>

          <section className="memory-profile-card" aria-label="用户画像">
            <header className="memory-profile-header">
              <div>
                <strong>
                  <Sparkles size={16} strokeWidth={2.2} />
                  用户画像
                </strong>
                <span className="memory-profile-badge">{profileSourceLabel(profile?.source)}</span>
              </div>
              {editingProfile ? (
                <div className="memory-profile-actions">
                  <button
                    type="button"
                    className="memory-primary-button"
                    disabled={savingProfile}
                    onClick={() => void saveProfile()}
                  >
                    <Check size={14} strokeWidth={2.4} />
                    {savingProfile ? "保存中..." : "保存"}
                  </button>
                  <button type="button" onClick={() => setEditingProfile(false)}>
                    取消
                  </button>
                </div>
              ) : (
                <div className="memory-profile-actions">
                  <button
                    type="button"
                    onClick={() => void refreshProfile()}
                    disabled={refreshingProfile || !memoryEnabled}
                  >
                    <Sparkles size={14} strokeWidth={2.2} />
                    {refreshingProfile ? "生成中..." : "重新生成"}
                  </button>
                  <button type="button" onClick={startEditProfile}>
                    <Pencil size={14} strokeWidth={2.2} />
                    编辑
                  </button>
                </div>
              )}
            </header>
            {editingProfile ? (
              <textarea
                className="memory-profile-editor"
                aria-label="编辑用户画像"
                value={profileDraft}
                maxLength={1200}
                rows={4}
                placeholder="用几行话描述你的身份、教学偏好与注意事项…"
                onChange={(event) => setProfileDraft(event.target.value)}
              />
            ) : profile?.content ? (
              <div className="memory-profile-content">
                {profile.content.split("\n").map((line, index) => (
                  <p key={index}>{line}</p>
                ))}
              </div>
            ) : (
              <p className="memory-profile-empty">
                还没有用户画像。多聊几句，或在上方添加记忆后点击「重新生成」。
              </p>
            )}
            <p className="memory-profile-note">
              画像会常驻注入主对话、教案生成、虚拟课堂与说课训练；记忆变化后会自动刷新，手动编辑的画像不会被自动覆盖。
            </p>
          </section>

          <section className="memory-add-card" aria-label="添加记忆">
            <form
              className="memory-add-form"
              onSubmit={(event) => {
                event.preventDefault();
                void addMemory();
              }}
            >
              <input
                type="text"
                value={newText}
                maxLength={240}
                disabled={!memoryEnabled || adding}
                placeholder={
                  memoryEnabled
                    ? "添加一条记忆，例如：我教初中数学，喜欢用情境导入新课"
                    : "记忆已关闭，开启后才能添加"
                }
                aria-label="新增记忆内容"
                onChange={(event) => setNewText(event.target.value)}
              />
              <select
                value={newKind}
                disabled={!memoryEnabled || adding}
                aria-label="记忆类型"
                onChange={(event) => setNewKind(event.target.value)}
              >
                {USER_KIND_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              <button
                type="submit"
                className="memory-primary-button"
                disabled={!memoryEnabled || adding || newText.trim().length < 4}
              >
                <Plus size={15} strokeWidth={2.4} />
                {adding ? "保存中..." : "添加记忆"}
              </button>
            </form>
          </section>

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
                  disabled={(overview?.total ?? 0) === 0}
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

          {!overview || overview.total === 0 ? (
            <div className="memory-empty">
              <Brain size={26} strokeWidth={1.9} />
              <strong>还没有长期记忆</strong>
              <p>
                在上方添加一条，或在对话中说「记住…」，也可以等助手从对话中自动提炼；之后会在对话、教案、课堂与说课中被引用。
              </p>
            </div>
          ) : (
            <div className="memory-groups">
              {groups.map((group) => (
                <section className="memory-group" key={group.label}>
                  <header className="memory-group-header">
                    <div>
                      <strong>{memoryNamespaceLabel(group.namespace)}</strong>
                      <span>{group.items.length} 条</span>
                      {group.isUser ? (
                        <span className="memory-group-tag">主对话 · 教案 · 课堂 · 说课共用</span>
                      ) : null}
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
                    {group.items.map((item) => {
                      const isEditing = editingKey === item.key;
                      return (
                        <article className="memory-item" key={`${group.label}:${item.key}`}>
                          <div className="memory-item-body">
                            {isEditing ? (
                              <div className="memory-item-editor">
                                <textarea
                                  value={editText}
                                  maxLength={240}
                                  rows={2}
                                  aria-label="编辑记忆内容"
                                  onChange={(event) => setEditText(event.target.value)}
                                />
                                <div className="memory-item-editor-actions">
                                  <select
                                    value={editKind}
                                    aria-label="记忆类型"
                                    onChange={(event) => setEditKind(event.target.value)}
                                  >
                                    {USER_KIND_OPTIONS.map((option) => (
                                      <option key={option.value} value={option.value}>
                                        {option.label}
                                      </option>
                                    ))}
                                  </select>
                                  <button
                                    type="button"
                                    className="memory-primary-button"
                                    disabled={savingEdit}
                                    onClick={() => void saveEditItem(item)}
                                  >
                                    <Check size={14} strokeWidth={2.4} />
                                    {savingEdit ? "保存中..." : "保存"}
                                  </button>
                                  <button type="button" onClick={() => setEditingKey(undefined)}>
                                    <X size={14} strokeWidth={2.2} />
                                    取消
                                  </button>
                                </div>
                              </div>
                            ) : (
                              <p>{item.value.text || "（空记忆）"}</p>
                            )}
                            <div className="memory-item-meta">
                              <span className="memory-kind-badge">{memoryKindLabel(item.value.kind)}</span>
                              {memorySourceLabel(item.value.source) ? (
                                <span>{memorySourceLabel(item.value.source)}</span>
                              ) : null}
                              {item.value.useCount ? (
                                <span>被引用 {item.value.useCount} 次</span>
                              ) : null}
                              {typeof item.value.confidence === "number" ? (
                                <span>置信度 {Math.round(item.value.confidence * 100)}%</span>
                              ) : null}
                              {item.value.reinforceCount ? (
                                <span>强化 {item.value.reinforceCount} 次</span>
                              ) : null}
                              <span>更新于 {formatUpdatedAt(item)}</span>
                            </div>
                          </div>
                          {!isEditing ? (
                            <div className="memory-item-actions">
                              {group.isUser ? (
                                <button
                                  className="memory-edit-button"
                                  type="button"
                                  aria-label={`编辑记忆：${item.value.text || item.key}`}
                                  title="编辑这条记忆"
                                  disabled={busyKey === item.key}
                                  onClick={() => startEditItem(item)}
                                >
                                  <Pencil size={15} strokeWidth={2.2} />
                                </button>
                              ) : null}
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
                            </div>
                          ) : null}
                        </article>
                      );
                    })}
                  </div>
                </section>
              ))}
            </div>
          )}
        </>
      )}
    </section>
  );
}
