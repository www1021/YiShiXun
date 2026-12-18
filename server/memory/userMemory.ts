import { callAgentService, getAgentRuntimeMode } from "../agentClient.js";
import { getCurrentUserId } from "../requestContext.js";
import type { ChatMessage, TextContentBlock } from "../ai/types.js";

/**
 * 豆包式用户长期记忆（Node BFF 侧）：
 * - 存储与检索复用 Python Agent Service 的 MemoryStore（命名空间 user/<userId>，按匿名用户隔离）；
 * - 主对话 / 教案 / 虚拟课堂 / 说课训练共用同一份用户画像 + 相关记忆；
 * - 显式「记住…」由 Python 确定性解析并立即写入；隐式抽取在回答结束后后台调用本地模型；
 * - 关闭记忆开关后停止召回与自动写入，已有数据保留。
 */

export function userMemoryNamespace(userId: string = getCurrentUserId()): string[] {
  return ["user", userId];
}

export const USER_MEMORY_KINDS = ["preference", "fact", "note"] as const;

export type UserMemoryKind = (typeof USER_MEMORY_KINDS)[number];

export type UserMemoryRef = {
  key?: string;
  text: string;
  kind?: string;
  source?: string;
  duplicate?: boolean;
};

export type UserMemoryContext = {
  enabled: boolean;
  profile: string;
  items: UserMemoryRef[];
};

export type UserMemoryIngestResult = {
  explicit: boolean;
  enabled: boolean;
  saved: UserMemoryRef[];
  stored: number;
  skipped: number;
};

const KIND_LABELS: Record<string, string> = {
  preference: "教学偏好",
  fact: "个人信息",
  note: "备注"
};

export function memoryKindLabel(kind?: string): string {
  return KIND_LABELS[kind || "note"] || "备注";
}

export function mergeMemoryRefs(
  ...groups: Array<UserMemoryRef[] | undefined>
): UserMemoryRef[] {
  const seen = new Set<string>();
  const result: UserMemoryRef[] = [];
  for (const group of groups) {
    for (const item of group || []) {
      const text = String(item?.text || "").trim();
      if (!text || seen.has(text)) {
        continue;
      }
      seen.add(text);
      result.push({ ...item, text });
    }
  }
  return result;
}

/**
 * 把用户画像与相关记忆格式化成注入提示词的文本块；两者都为空时返回空串。
 */
export function formatMemoryContext(
  profile: string,
  items: Array<{ text?: string; kind?: string }>
): string {
  const profileText = String(profile || "").trim();
  const entries = (items || [])
    .map((item) => ({
      text: String(item?.text || "").trim(),
      kind: item?.kind
    }))
    .filter((item) => item.text);
  if (!profileText && entries.length === 0) {
    return "";
  }
  const lines: string[] = [
    "",
    "",
    "[用户长期记忆]",
    "以下是用户（一位师范生或教师）的画像与长期记忆，请在回答中自然参考其偏好与背景；不要逐条复述，也不要编造记忆中没有的信息。"
  ];
  if (profileText) {
    lines.push("用户画像：", profileText.slice(0, 600));
  }
  if (entries.length) {
    lines.push("相关长期记忆：");
    for (const entry of entries.slice(0, 6)) {
      lines.push(`- [${memoryKindLabel(entry.kind)}] ${entry.text.slice(0, 140)}`);
    }
  }
  return lines.join("\n");
}

function findLastUserMessageIndex(messages: ChatMessage[]): number {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    if (messages[index]?.role === "user") {
      return index;
    }
  }
  return -1;
}

/**
 * 把长期记忆文本块追加到最后一条用户消息末尾（与知识库上下文注入方式一致，不改 system prompt）。
 */
export function attachMemoryContextToMessages(
  messages: ChatMessage[],
  memoryBlock: string
): ChatMessage[] {
  const block = String(memoryBlock || "").trim();
  if (!block) {
    return messages;
  }
  const lastUserIndex = findLastUserMessageIndex(messages);
  if (lastUserIndex < 0) {
    return messages;
  }
  const contextBlock: TextContentBlock = { type: "text", text: block };
  return messages.map((message, index) => {
    if (index !== lastUserIndex) {
      return message;
    }
    if (typeof message.content === "string") {
      return {
        ...message,
        content: [{ type: "text" as const, text: message.content }, contextBlock]
      } as ChatMessage;
    }
    if (Array.isArray(message.content)) {
      return {
        ...message,
        content: [...message.content, contextBlock]
      } as ChatMessage;
    }
    return message;
  });
}

export async function loadUserMemoryContext(query: string): Promise<UserMemoryContext> {
  if (getAgentRuntimeMode() !== "python") {
    return { enabled: false, profile: "", items: [] };
  }
  try {
    const profilePayload = await callAgentService<{
      enabled?: boolean;
      content?: string;
      source?: string;
    }>("/agent/memory/profile", { timeoutMs: 4000 });
    if (profilePayload?.enabled === false) {
      return { enabled: false, profile: "", items: [] };
    }
    const profile =
      typeof profilePayload?.content === "string" ? profilePayload.content.trim() : "";
    let items: UserMemoryRef[] = [];
    const trimmed = String(query || "").trim();
    if (trimmed) {
      try {
        const search = await callAgentService<{
          items?: Array<{
            key?: string;
            value?: { text?: string; kind?: string; source?: string };
          }>;
        }>("/agent/memory/search", {
          body: {
            namespace: userMemoryNamespace(),
            query: trimmed.slice(0, 300),
            limit: 4,
            kinds: USER_MEMORY_KINDS,
            track: true
          },
          timeoutMs: 6000
        });
        items = (search?.items || [])
          .map((item) => ({
            key: item.key,
            text: String(item.value?.text || "").trim(),
            kind: item.value?.kind || "note",
            source: item.value?.source
          }))
          .filter((item) => item.text);
      } catch {
        items = [];
      }
    }
    return { enabled: true, profile, items };
  } catch {
    return { enabled: false, profile: "", items: [] };
  }
}

export async function ingestUserMemory(text: string): Promise<UserMemoryIngestResult> {
  const empty: UserMemoryIngestResult = {
    explicit: false,
    enabled: false,
    saved: [],
    stored: 0,
    skipped: 0
  };
  if (getAgentRuntimeMode() !== "python" || !String(text || "").trim()) {
    return empty;
  }
  try {
    const result = await callAgentService<Partial<UserMemoryIngestResult>>(
      "/agent/memory/ingest",
      {
        body: {
          text: text.slice(0, 500),
          namespace: userMemoryNamespace(),
          source: "explicit"
        },
        timeoutMs: 5000
      }
    );
    return {
      explicit: result?.explicit === true,
      enabled: result?.enabled !== false,
      saved: Array.isArray(result?.saved) ? result.saved : [],
      stored: typeof result?.stored === "number" ? result.stored : 0,
      skipped: typeof result?.skipped === "number" ? result.skipped : 0
    };
  } catch {
    return empty;
  }
}

export function isAutoMemoryExtractEnabled(): boolean {
  return (process.env.AGENT_MEMORY_AUTO_EXTRACT_ENABLED || "1").trim() !== "0";
}

/**
 * 回答结束后后台调用本地模型提炼用户记忆；有新记忆时顺带刷新画像。
 * 永不抛出异常，不阻塞对话。
 */
export async function extractUserMemories(text: string): Promise<number> {
  if (
    getAgentRuntimeMode() !== "python" ||
    !isAutoMemoryExtractEnabled() ||
    String(text || "").trim().length < 12
  ) {
    return 0;
  }
  try {
    const result = await callAgentService<{ stored?: Array<{ key?: string; text?: string }> }>(
      "/agent/memory/extract",
      {
        body: {
          namespace: userMemoryNamespace(),
          text: text.slice(0, 2400),
          kind: "note",
          maxItems: 3,
          source: "chat_extract",
          user: true
        },
        timeoutMs: 30000
      }
    );
    const stored = Array.isArray(result?.stored) ? result.stored : [];
    if (stored.length > 0) {
      void refreshUserProfile().catch(() => undefined);
    }
    return stored.length;
  } catch {
    return 0;
  }
}

export async function refreshUserProfile(force = false): Promise<void> {
  if (getAgentRuntimeMode() !== "python") {
    return;
  }
  try {
    await callAgentService("/agent/memory/profile/refresh", {
      body: { force },
      timeoutMs: 30000
    });
  } catch {
    // 画像刷新失败不影响主流程，下次写入或手动刷新会重试
  }
}

export async function rememberUserMemory(options: {
  text: string;
  kind?: string;
  source?: string;
  confidence?: number;
}): Promise<{ stored?: boolean; reason?: string; key?: string }> {
  if (getAgentRuntimeMode() !== "python") {
    throw new Error("长期记忆仅在 Python Agent Runtime 下启用。");
  }
  return callAgentService<{ stored?: boolean; reason?: string; key?: string }>(
    "/agent/memory/remember",
    {
      body: {
        namespace: userMemoryNamespace(),
        text: options.text,
        kind: options.kind || "note",
        confidence: options.confidence ?? 0.9,
        source: options.source || "manual",
        metadata: { manual: options.source === "manual" }
      },
      timeoutMs: 6000
    }
  );
}
