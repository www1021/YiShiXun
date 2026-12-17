import { chatCompletion } from "./gateway.js";
import { DEFAULT_JUDGE_SYSTEM_PROMPT, resolveSystemPrompt } from "./prompts.js";
import type { ChatMessage, TokenUsage } from "./types.js";

export type JudgeCriterion = {
  name: string;
  description: string;
};

export type JudgeDimension = {
  name: string;
  score: number;
  comment: string;
  evidence: string;
};

export type JudgeResult = {
  overallScore: number;
  dimensions: JudgeDimension[];
  diagnosis: string[];
  suggestions: string[];
  nextTask: string;
};

export type LlmJudgeMeta = {
  provider: string;
  model: string;
  rubricVersion: string;
  judgeAttempts: number;
  usage: TokenUsage;
  latencyMs: number;
};

export type LlmJudgeResponse = {
  result: JudgeResult;
  meta: LlmJudgeMeta;
};

export type LlmJudgeRequest = {
  task: string;
  rubricVersion: string;
  system?: string;
  /** 追加在 system prompt 之后的训练类型/规则说明（与远端可版本化的 base prompt 分离） */
  systemSuffix?: string;
  criteria: JudgeCriterion[];
  materialLabel: string;
  material: string;
  context?: string;
  extraRules?: string[];
  maxTokens?: number;
  timeoutMs?: number;
  provider?: string;
  fallbacks?: string[];
  model?: string;
};

export class LlmJudgeError extends Error {
  readonly code: "unavailable" | "invalid_output";

  constructor(
    message: string,
    options: { code: "unavailable" | "invalid_output"; cause?: unknown }
  ) {
    super(message);
    this.name = "LlmJudgeError";
    this.code = options.code;
    if (options.cause !== undefined) {
      (this as { cause?: unknown }).cause = options.cause;
    }
  }
}

export async function runLlmJudge(request: LlmJudgeRequest): Promise<LlmJudgeResponse> {
  if (request.criteria.length === 0) {
    throw new LlmJudgeError("LLM 评委缺少评分维度配置", { code: "unavailable" });
  }

  const rubricText = request.criteria
    .map((criterion, index) => `${index + 1}. ${criterion.name}：${criterion.description}`)
    .join("\n");
  const schemaExample = [
    "{",
    '  "dimensions": [',
    '    {"name": "维度名称", "score": 0-100 的整数, "evidence": "引用待评材料中的原文片段", "comment": "结合证据的具体诊断与改进方向"}',
    "  ],",
    '  "diagnosis": ["主要问题或亮点，并说明依据"],',
    '  "suggestions": ["可执行的改进建议"],',
    '  "nextTask": "下一步训练任务"',
    "}"
  ].join("\n");
  const rules = [
    ...(request.extraRules || []),
    "dimensions 必须覆盖全部评分维度，name 必须与维度名称完全一致，顺序一致。",
    "score 为 0–100 的整数；evidence 和 comment 不能为空。",
    "diagnosis 与 suggestions 各 1–5 条，nextTask 为一句话。"
  ];

  const userPrompt = [
    `评分对象：${request.materialLabel}`,
    request.context ? `补充参考（仅可作为对照依据，不得编造）：\n${request.context}` : "",
    `评分维度与标准：\n${rubricText}`,
    `待评材料：\n<<<材料开始>>>\n${request.material}\n<<<材料结束>>>`,
    `评分要求：\n${rules.map((rule) => `- ${rule}`).join("\n")}`,
    `输出 JSON 结构示例（字段含义保持一致，内容替换为你的真实判断）：\n${schemaExample}`
  ]
    .filter(Boolean)
    .join("\n\n");

  const baseSystem = request.system || (await resolveSystemPrompt("judge"));
  const systemPrompt = request.systemSuffix
    ? `${baseSystem}\n${request.systemSuffix}`
    : baseSystem;
  const messages: ChatMessage[] = [{ role: "user", content: userPrompt }];
  const maxTokens = request.maxTokens ?? 2048;
  const timeoutMs = request.timeoutMs ?? numberFromEnv("LLM_JUDGE_TIMEOUT_MS", 60000);
  const provider = request.provider || process.env.LLM_JUDGE_PROVIDER || undefined;
  const fallbacks =
    request.fallbacks ?? parseListFromEnv("LLM_JUDGE_FALLBACKS");

  const startedAt = Date.now();
  const usage: TokenUsage = {
    promptTokens: 0,
    completionTokens: 0,
    totalTokens: 0,
    estimated: false
  };
  let judgeAttempts = 0;
  let lastIssues: string[] = [];
  let previousRaw = "";
  let lastProvider = "unknown";
  let lastModel = "unknown";

  for (let attempt = 1; attempt <= 2; attempt += 1) {
    judgeAttempts = attempt;

    if (attempt > 1) {
      messages.push({ role: "assistant", content: previousRaw.slice(0, 4000) });
      messages.push({
        role: "user",
        content: [
          `上一次输出未通过结构校验：${lastIssues.join("；")}。`,
          `请重新输出完整、合法的 JSON 对象，必须包含全部 ${request.criteria.length} 个维度（${request.criteria
            .map((item) => item.name)
            .join("、")}），不要输出任何额外文字。`
        ].join("\n")
      });
    }

    let callResult;
    try {
      callResult = await chatCompletion({
        provider,
        fallbacks,
        model: request.model,
        system: systemPrompt,
        messages,
        maxTokens,
        temperature: 0.2,
        timeoutMs,
        task: request.task
      });
    } catch (error) {
      throw new LlmJudgeError(
        `LLM 评委调用失败：${error instanceof Error ? error.message : String(error)}`,
        { code: "unavailable", cause: error }
      );
    }

    judgeAttempts = attempt;
    previousRaw = callResult.text;
    lastProvider = callResult.provider;
    lastModel = callResult.model;
    usage.promptTokens += callResult.usage.promptTokens;
    usage.completionTokens += callResult.usage.completionTokens;
    usage.totalTokens += callResult.usage.totalTokens;
    usage.estimated = usage.estimated || callResult.usage.estimated;

    let parsed: unknown;
    try {
      parsed = parseJsonObjectFromText(callResult.text);
    } catch (error) {
      lastIssues = [error instanceof Error ? error.message : "输出不是合法 JSON"];
      continue;
    }

    const validation = validateJudgeOutput(parsed, request.criteria);
    if (validation.result) {
      return {
        result: validation.result,
        meta: {
          provider: lastProvider,
          model: lastModel,
          rubricVersion: request.rubricVersion,
          judgeAttempts,
          usage,
          latencyMs: Date.now() - startedAt
        }
      };
    }

    lastIssues = validation.issues;
  }

  throw new LlmJudgeError(
    `LLM 评委输出未通过结构校验：${lastIssues.join("；") || "未知原因"}`,
    { code: "invalid_output" }
  );
}

export function parseJsonObjectFromText(text: string): unknown {
  const trimmed = text.trim();
  const fenced = trimmed.match(/```(?:json)?\s*([\s\S]*?)```/i);
  const candidates = [fenced?.[1], trimmed].filter(
    (item): item is string => Boolean(item && item.trim())
  );

  for (const candidate of candidates) {
    const start = candidate.indexOf("{");
    if (start < 0) {
      continue;
    }
    const objectText = extractBalancedObject(candidate, start);
    if (!objectText) {
      continue;
    }
    try {
      return JSON.parse(objectText) as unknown;
    } catch {
      // try next candidate
    }
  }

  throw new Error("模型未返回可解析的 JSON 对象");
}

function extractBalancedObject(text: string, start: number) {
  let depth = 0;
  let inString = false;
  let escaped = false;

  for (let index = start; index < text.length; index += 1) {
    const char = text[index];

    if (inString) {
      if (escaped) {
        escaped = false;
      } else if (char === "\\") {
        escaped = true;
      } else if (char === "\"") {
        inString = false;
      }
      continue;
    }

    if (char === "\"") {
      inString = true;
    } else if (char === "{") {
      depth += 1;
    } else if (char === "}") {
      depth -= 1;
      if (depth === 0) {
        return text.slice(start, index + 1);
      }
    }
  }

  return "";
}

export function validateJudgeOutput(
  raw: unknown,
  criteria: JudgeCriterion[]
): { result?: JudgeResult; issues: string[] } {
  const issues: string[] = [];

  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { issues: ["输出不是 JSON 对象"] };
  }

  const candidate = raw as Record<string, unknown>;
  const rawDimensions = candidate.dimensions;
  if (!Array.isArray(rawDimensions) || rawDimensions.length === 0) {
    return { issues: ["缺少 dimensions 数组"] };
  }

  const byName = new Map<string, Record<string, unknown>>();
  for (const item of rawDimensions) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      continue;
    }
    const record = item as Record<string, unknown>;
    const name = typeof record.name === "string" ? record.name.trim() : "";
    if (name) {
      byName.set(name, record);
    }
  }

  const dimensions: JudgeDimension[] = [];
  for (const criterion of criteria) {
    const item = byName.get(criterion.name);
    if (!item) {
      issues.push(`缺少维度「${criterion.name}」`);
      continue;
    }

    const rawScore = item.score;
    const score = typeof rawScore === "number" ? Math.round(rawScore) : Number.NaN;
    if (!Number.isFinite(score) || score < 0 || score > 100) {
      issues.push(`维度「${criterion.name}」score 必须是 0–100 的数字`);
    }

    const evidence = typeof item.evidence === "string" ? item.evidence.trim() : "";
    if (evidence.length < 2) {
      issues.push(`维度「${criterion.name}」缺少 evidence 原文依据`);
    }

    const comment = typeof item.comment === "string" ? item.comment.trim() : "";
    if (comment.length < 2) {
      issues.push(`维度「${criterion.name}」缺少 comment 评语`);
    }

    if (Number.isFinite(score) && evidence.length >= 2 && comment.length >= 2) {
      dimensions.push({
        name: criterion.name,
        score: Math.max(0, Math.min(100, score)),
        evidence,
        comment
      });
    }
  }

  const diagnosis = normalizeStringList(candidate.diagnosis);
  if (diagnosis.length === 0) {
    issues.push("缺少 diagnosis 诊断列表");
  }

  const suggestions = normalizeStringList(candidate.suggestions);
  if (suggestions.length === 0) {
    issues.push("缺少 suggestions 建议列表");
  }

  const nextTask =
    typeof candidate.nextTask === "string" && candidate.nextTask.trim()
      ? candidate.nextTask.trim().slice(0, 300)
      : "";
  if (!nextTask) {
    issues.push("缺少 nextTask");
  }

  if (issues.length > 0 || dimensions.length !== criteria.length) {
    return { issues };
  }

  const overallScore = Math.round(
    dimensions.reduce((total, dimension) => total + dimension.score, 0) / dimensions.length
  );

  return {
    issues: [],
    result: {
      overallScore,
      dimensions,
      diagnosis: diagnosis.slice(0, 5),
      suggestions: suggestions.slice(0, 5),
      nextTask
    }
  };
}

function normalizeStringList(value: unknown) {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .filter((item): item is string => typeof item === "string")
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

function parseListFromEnv(name: string): string[] | undefined {
  const raw = process.env[name];
  if (raw === undefined) {
    return undefined;
  }
  return raw
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function numberFromEnv(name: string, fallback: number) {
  const value = Number(process.env[name]);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

export { DEFAULT_JUDGE_SYSTEM_PROMPT };
