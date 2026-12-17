import { getLangfuseClient } from "../observability.js";

/**
 * Prompt 管理：评委与调度智能体的 system prompt 默认走内置文案，
 * 若配置了 Langfuse（LANGFUSE_PUBLIC_KEY/SECRET_KEY）则优先从 Langfuse Prompt Management
 * 按名称拉取 production 版本，支持版本回滚 / 灰度 / 列表化维护；
 * 拉取失败、超时或未启用时自动回退内置文案，不阻塞主流程。
 *
 * 环境变量：
 *   LANGFUSE_PROMPT_JUDGE=/ LANGFUSE_PROMPT_ORCHESTRATOR  提示词名称（默认 yishixun-judge-system / yishixun-orchestrator-system）
 *   LANGFUSE_PROMPT_LABEL=production                     拉取的标签（默认 production）
 *   LANGFUSE_PROMPT_CACHE_TTL_MS=60000                   本地缓存时间
 *   LANGFUSE_PROMPT_MANAGEMENT=off                       关闭远端提示词，强制使用内置文案
 */

export const DEFAULT_JUDGE_SYSTEM_PROMPT = [
  "你是一名严格的教师教育评审专家（LLM 评委），负责依据给定量表对师范生训练任务进行诊断性评分。",
  "只依据待评材料中的内容评分，不臆造材料中没有的依据；不要因为训练者身份或语气而放宽标准。",
  "评分有区分度：优秀 85–95，合格 70–84，待改进 50–69，严重不足低于 50；除非材料明确达到优秀标准，否则不要给 90 分以上。",
  "每个维度都必须引用待评材料中的原文片段作为 evidence；若材料未体现该维度，evidence 写明“材料未体现该维度证据”并给低分。",
  "评语必须指向具体证据与可执行的改进方向，禁止空泛套话。",
  "只输出一个严格合法的 JSON 对象，不要输出 Markdown 代码块或额外解释。"
].join("\n");

export const DEFAULT_ORCHESTRATOR_SYSTEM_PROMPT = [
  "你是师范生模拟课堂的调度智能体，负责根据当前课堂状态决定这一轮由谁回应、是否触发课堂事件、给教师什么观察提示。",
  "必须通过调用工具来表达决定；工具参数必须严格符合 schema。工具返回错误时根据错误信息修正后重试。",
  "若教师只是问候、纪律管理、过渡或总结，可以不调用 select_responders；触发课堂事件要克制，没有充分依据不要触发。",
  "所有决定都必须基于给定课堂状态与教师发言，不要臆造不存在的学生或事件。",
  "完成工具调用后，用一句话总结你的调度决定。"
].join("\n");

export type ManagedPromptKey = "judge" | "orchestrator";

const PROMPT_DEFINITIONS: Record<
  ManagedPromptKey,
  { envName: string; defaultName: string; fallback: string }
> = {
  judge: {
    envName: "LANGFUSE_PROMPT_JUDGE",
    defaultName: "yishixun-judge-system",
    fallback: DEFAULT_JUDGE_SYSTEM_PROMPT
  },
  orchestrator: {
    envName: "LANGFUSE_PROMPT_ORCHESTRATOR",
    defaultName: "yishixun-orchestrator-system",
    fallback: DEFAULT_ORCHESTRATOR_SYSTEM_PROMPT
  }
};

const DEFAULT_CACHE_TTL_MS = 60_000;
const DEFAULT_FETCH_TIMEOUT_MS = 3_000;

const promptCache = new Map<string, { text: string; expiresAt: number }>();
const inFlight = new Map<string, Promise<string>>();

export function clearPromptCacheForTests() {
  promptCache.clear();
  inFlight.clear();
}

export function getManagedPromptName(key: ManagedPromptKey) {
  return (
    process.env[PROMPT_DEFINITIONS[key].envName]?.trim() ||
    PROMPT_DEFINITIONS[key].defaultName
  );
}

/**
 * 解析 system prompt：优先 Langfuse Prompt Management，失败/未配置时回退内置文案。
 * 返回值保证非空，调用方只需 await 后直接当字符串用。
 */
export async function resolveSystemPrompt(key: ManagedPromptKey): Promise<string> {
  const definition = PROMPT_DEFINITIONS[key];
  const promptName = getManagedPromptName(key);

  if (process.env.LANGFUSE_PROMPT_MANAGEMENT === "off") {
    return definition.fallback;
  }

  const client = getLangfuseClient();
  if (!client || !promptName) {
    return definition.fallback;
  }

  const now = Date.now();
  const cached = promptCache.get(promptName);
  if (cached && cached.expiresAt > now) {
    return cached.text;
  }

  const pending = inFlight.get(promptName);
  if (pending) {
    return pending;
  }

  const ttlMs = positiveNumberFromEnv(
    "LANGFUSE_PROMPT_CACHE_TTL_MS",
    DEFAULT_CACHE_TTL_MS
  );
  const fetchTimeoutMs = positiveNumberFromEnv(
    "LANGFUSE_PROMPT_FETCH_TIMEOUT_MS",
    DEFAULT_FETCH_TIMEOUT_MS
  );

  const task = (async () => {
    try {
      const prompt = await client.prompt.get(promptName, {
        type: "text",
        label: process.env.LANGFUSE_PROMPT_LABEL?.trim() || "production",
        fallback: definition.fallback,
        cacheTtlSeconds: Math.max(1, Math.round(ttlMs / 1000)),
        maxRetries: 0,
        fetchTimeoutMs
      });
      const compiled = prompt.compile();
      const text =
        typeof compiled === "string" && compiled.trim()
          ? compiled.trim()
          : definition.fallback;
      promptCache.set(promptName, { text, expiresAt: Date.now() + ttlMs });
      return text;
    } catch {
      // 远端提示词不可用不影响业务；短暂缓存 fallback，避免每个请求都去超时重试
      promptCache.set(promptName, {
        text: definition.fallback,
        expiresAt: Date.now() + Math.min(ttlMs, 10_000)
      });
      return definition.fallback;
    } finally {
      inFlight.delete(promptName);
    }
  })();

  inFlight.set(promptName, task);
  return task;
}

function positiveNumberFromEnv(name: string, fallback: number) {
  const value = Number(process.env[name]);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}
