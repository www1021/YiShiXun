import { AgentServiceError, callAgentService, getAgentServiceUrl } from "./agentClient.js";
import { getCurrentUserId } from "./requestContext.js";
import type { LessonPlanDraft, LessonPlanInput, LessonPlanSection } from "./lessonPlanService.js";

/**
 * Node BFF -> Python 备课工作流（LangGraph：retrieve → draft → critic → revise）的契约适配。
 * Python 负责检索、生成、评审与修订闭环；Node 把结果映射回现有 LessonPlanDraft，
 * 后续诊断、对比、导出逻辑保持不变。
 *
 * 两种模式：
 * - generate：retrieve → draft → critic →（低于阈值且轮次未满）revise → critic → finalize
 * - refine：retrieve → critic(现有教案) → revise(至少 1 轮) → critic → finalize
 */

export const DEFAULT_LESSON_TIMEOUT_MS = 180000;

export type PythonLessonMode = "generate" | "refine";

export type LessonTraceStep = {
  node: string;
  ok: boolean;
  latencyMs: number;
  detail?: string;
};

export type PythonLessonDraft = {
  title?: string;
  sections?: Array<{ heading?: string; body?: string; bullets?: string[] }>;
  sourceNote?: string;
};

export type PythonLessonCritique = {
  overallScore?: number;
  source?: string;
  issues?: string[];
  suggestions?: string[];
  round?: number;
};

export type LessonMemoryRef = {
  key?: string;
  text: string;
  kind?: string;
};

export type PythonLessonResponse = {
  mode?: PythonLessonMode;
  draft?: PythonLessonDraft;
  draftSource?: string;
  critique?: PythonLessonCritique;
  critiques?: PythonLessonCritique[];
  knowledge?: Array<{
    documentName?: string;
    headingPath?: string;
    snippet?: string;
    score?: number;
    source?: string;
    server?: string;
  }>;
  memories?: Array<{ key?: string; text?: string; kind?: string }>;
  userProfile?: string;
  revisionCount?: number;
  stoppedBy?: string;
  trace?: LessonTraceStep[];
  provider?: string;
  model?: string;
  latencyMs?: number;
};

export type LessonExternalCitation = {
  documentName: string;
  headingPath?: string;
  snippet: string;
  score: number;
  server: string;
};

export type LessonReviewRound = {
  round: number;
  score?: number;
  issues: string[];
  suggestions: string[];
};

export type LessonReviewSummary = {
  initialScore?: number;
  finalScore?: number;
  revisionCount: number;
  stoppedBy: string;
  issues: string[];
  suggestions: string[];
  rounds: LessonReviewRound[];
};

export type LessonWorkflowMeta = {
  provider?: string;
  model?: string;
  draftSource: string;
  revisionCount: number;
  stoppedBy: string;
  overallScore?: number;
  trace: LessonTraceStep[];
  workflowLatencyMs?: number;
  review?: LessonReviewSummary;
  /** 来自外部 MCP（如 Filesystem）教研资料的命中片段，供 BFF 合入引用与展示 */
  externalCitations?: LessonExternalCitation[];
  /** 本次教案生成参考的用户长期记忆（画像与偏好），供前端展示 */
  memoryRefs?: LessonMemoryRef[];
  userProfile?: string;
};

export type PythonLessonStepEvent = {
  node: string;
  round?: number;
  score?: number;
  issues?: number;
  suggestions?: number;
  hits?: number;
  externalHits?: number;
  memories?: number;
  sections?: number;
  revisionCount?: number;
  changed?: boolean;
  stoppedBy?: string;
  ok?: boolean;
  latencyMs?: number;
  detail?: string;
};

export type PythonLessonOptions = {
  mode?: PythonLessonMode;
  currentDraft?: LessonPlanDraft;
  maxRevisions?: number;
  qualityThreshold?: number;
};

export type StreamPythonLessonHandlers = {
  onStep?: (step: PythonLessonStepEvent) => void;
  signal?: AbortSignal;
  timeoutMs?: number;
};

function describeError(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

function normalizeReviewList(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((item) => (typeof item === "string" ? item.trim() : ""))
    .filter(Boolean)
    .slice(0, 6);
}

function normalizeLessonMemoryRefs(response: PythonLessonResponse): LessonMemoryRef[] {
  const items = Array.isArray(response.memories) ? response.memories : [];
  const result: LessonMemoryRef[] = [];
  for (const item of items) {
    const text = typeof item?.text === "string" ? item.text.trim() : "";
    if (!text) {
      continue;
    }
    result.push({
      key: typeof item.key === "string" ? item.key : undefined,
      text: text.slice(0, 180),
      kind: typeof item.kind === "string" ? item.kind : "note"
    });
    if (result.length >= 6) {
      break;
    }
  }
  return result;
}

function buildExternalCitations(response: PythonLessonResponse): LessonExternalCitation[] {
  const items = Array.isArray(response.knowledge) ? response.knowledge : [];
  const seen = new Set<string>();
  const result: LessonExternalCitation[] = [];
  for (const item of items) {
    if (item?.source !== "mcp") {
      continue;
    }
    const documentName = typeof item.documentName === "string" ? item.documentName.trim() : "";
    const snippet = typeof item.snippet === "string" ? item.snippet.trim() : "";
    if (!documentName || !snippet) {
      continue;
    }
    const headingPath = typeof item.headingPath === "string" ? item.headingPath.trim() : "";
    const dedupeKey = `${documentName}|${headingPath}`;
    if (seen.has(dedupeKey)) {
      continue;
    }
    seen.add(dedupeKey);
    result.push({
      documentName,
      headingPath: headingPath || undefined,
      snippet: snippet.slice(0, 200),
      score: typeof item.score === "number" && Number.isFinite(item.score) ? item.score : 0.6,
      server: typeof item.server === "string" && item.server ? item.server : "filesystem"
    });
    if (result.length >= 4) {
      break;
    }
  }
  return result;
}

function buildLessonReview(
  response: PythonLessonResponse,
  options: { revisionCount: number; stoppedBy: string; finalScore?: number }
): LessonReviewSummary {
  const { revisionCount, stoppedBy, finalScore } = options;
  const critiques =
    Array.isArray(response.critiques) && response.critiques.length
      ? response.critiques
      : response.critique
        ? [response.critique]
        : [];
  const rounds: LessonReviewRound[] = critiques.map((item, index) => ({
    round: typeof item.round === "number" ? item.round : index + 1,
    score: typeof item.overallScore === "number" ? item.overallScore : undefined,
    issues: normalizeReviewList(item.issues),
    suggestions: normalizeReviewList(item.suggestions)
  }));
  const finalRound = rounds.at(-1);
  return {
    initialScore: rounds[0]?.score,
    finalScore,
    revisionCount,
    stoppedBy,
    issues: finalRound?.issues ?? [],
    suggestions: finalRound?.suggestions ?? [],
    rounds
  };
}

function lessonTimeoutMs() {
  const configured = Number(process.env.AGENT_LESSON_TIMEOUT_MS || "");
  return Number.isFinite(configured) && configured > 0 ? configured : DEFAULT_LESSON_TIMEOUT_MS;
}

function sanitizeSections(
  sections: PythonLessonDraft["sections"]
): LessonPlanSection[] {
  const result: LessonPlanSection[] = [];
  for (const section of sections || []) {
    const heading = typeof section?.heading === "string" ? section.heading.trim() : "";
    if (!heading) {
      continue;
    }
    const body = typeof section.body === "string" ? section.body.trim() : "";
    const bullets = Array.isArray(section.bullets)
      ? section.bullets
          .filter((item): item is string => typeof item === "string" && Boolean(item.trim()))
          .map((item) => item.trim())
      : [];
    const next: LessonPlanSection = { heading };
    if (body) {
      next.body = body;
    }
    if (bullets.length) {
      next.bullets = bullets;
    }
    if (next.body || next.bullets) {
      result.push(next);
    }
  }
  return result;
}

export function mapPythonLessonResponse(
  response: PythonLessonResponse,
  input: LessonPlanInput,
  mode: PythonLessonMode = "generate"
): { draft: LessonPlanDraft; meta: LessonWorkflowMeta } {
  const sections = sanitizeSections(response.draft?.sections);
  if (sections.length < 3) {
    throw new Error("Python 备课工作流返回的教案章节不完整");
  }
  const critique = response.critique || response.critiques?.at(-1) || {};
  const overallScore =
    typeof critique.overallScore === "number" ? critique.overallScore : undefined;
  const revisionCount =
    typeof response.revisionCount === "number" ? response.revisionCount : 0;
  const stoppedBy = response.stoppedBy || "completed";
  // 优化模式下旧稿 sourceNote 可能已带有上一轮「反思闭环」说明，先剥离再统一追加，避免重复。
  const baseNote = (response.draft?.sourceNote || "")
    .replace(/\s*反思闭环：[^。]*。/g, "")
    .trim();
  const sourceNote = [
    baseNote ||
      (mode === "refine"
        ? "由 Python LangGraph 备课工作流优化。"
        : "由 Python LangGraph 备课工作流生成。"),
    `反思闭环：修订 ${revisionCount} 轮，评审判定 ${stoppedBy}${
      overallScore !== undefined ? `（${overallScore} 分）` : ""
    }。`
  ].join(" ");
  const title =
    typeof response.draft?.title === "string" && response.draft.title.trim()
      ? response.draft.title.trim()
      : `${input.subject}《${input.topic}》教案`;
  const draft: LessonPlanDraft = {
    title,
    input,
    sections,
    sourceNote,
    version: 1,
    createdAt: new Date().toISOString()
  };
  return {
    draft,
    meta: {
      provider: response.provider,
      model: response.model,
      draftSource: response.draftSource || "unknown",
      revisionCount,
      stoppedBy,
      overallScore,
      trace: Array.isArray(response.trace) ? response.trace : [],
      workflowLatencyMs: response.latencyMs,
      review: buildLessonReview(response, { revisionCount, stoppedBy, finalScore: overallScore }),
      externalCitations: buildExternalCitations(response),
      memoryRefs: normalizeLessonMemoryRefs(response),
      userProfile:
        typeof response.userProfile === "string" && response.userProfile.trim()
          ? response.userProfile.trim()
          : undefined
    }
  };
}

function buildLessonRequestBody(input: LessonPlanInput, options: PythonLessonOptions) {
  const mode: PythonLessonMode = options.mode === "refine" ? "refine" : "generate";
  const body: Record<string, unknown> = {
    input: {
      subject: input.subject,
      grade: input.grade,
      topic: input.topic,
      duration: input.duration,
      textbookContext: input.textbookContext,
      studentProfile: input.studentProfile,
      knowledgeBaseIds: input.knowledgeBaseIds,
      skills: input.skills
    },
    mode,
    maxRevisions: options.maxRevisions ?? 1,
    qualityThreshold: options.qualityThreshold ?? 80
  };
  if (mode === "refine" && options.currentDraft) {
    body.currentDraft = {
      title: options.currentDraft.title,
      sections: options.currentDraft.sections,
      sourceNote: options.currentDraft.sourceNote
    };
  }
  return body;
}

export async function runPythonLessonWorkflow(
  input: LessonPlanInput,
  options: PythonLessonOptions = {}
): Promise<{ draft: LessonPlanDraft; meta: LessonWorkflowMeta }> {
  const mode: PythonLessonMode = options.mode === "refine" ? "refine" : "generate";
  const response = await callAgentService<PythonLessonResponse>("/agent/lesson/draft", {
    method: "POST",
    body: buildLessonRequestBody(input, options),
    timeoutMs: lessonTimeoutMs()
  });
  return mapPythonLessonResponse(response || {}, input, mode);
}

function parseSseBlock(raw: string): { event: string; data: string } | null {
  const lines = raw.split(/\r?\n/);
  let event = "message";
  const dataLines: string[] = [];
  for (const line of lines) {
    if (line.startsWith("event:")) {
      event = line.slice(6).trim() || "message";
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).replace(/^ /, ""));
    }
  }
  if (!dataLines.length) {
    return null;
  }
  return { event, data: dataLines.join("\n") };
}

/**
 * 流式调用 Python 备课工作流：逐节点回调进度事件，最终返回与 runPythonLessonWorkflow
 * 相同结构的 { draft, meta }。SSE 事件：step / done / error。
 */
export async function streamPythonLessonWorkflow(
  input: LessonPlanInput,
  options: PythonLessonOptions,
  handlers: StreamPythonLessonHandlers = {}
): Promise<{ draft: LessonPlanDraft; meta: LessonWorkflowMeta }> {
  const mode: PythonLessonMode = options.mode === "refine" ? "refine" : "generate";
  const timeoutSignal = AbortSignal.timeout(handlers.timeoutMs ?? lessonTimeoutMs());
  const signal = handlers.signal
    ? AbortSignal.any([handlers.signal, timeoutSignal])
    : timeoutSignal;

  let response: Response;
  try {
    response = await fetch(`${getAgentServiceUrl()}/agent/lesson/draft/stream`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        accept: "text/event-stream",
        "x-user-id": getCurrentUserId()
      },
      body: JSON.stringify(buildLessonRequestBody(input, options)),
      signal
    });
  } catch (error) {
    throw new AgentServiceError(`agent-service unreachable: ${describeError(error)}`);
  }

  if (!response.ok || !response.body) {
    const rawText = await response.text().catch(() => "");
    throw new AgentServiceError(
      `agent-service responded with ${response.status}`,
      response.status,
      rawText
    );
  }

  const state: { done: PythonLessonResponse | null; error: string | null } = {
    done: null,
    error: null
  };
  const handleBlock = (block: string) => {
    const parsed = parseSseBlock(block);
    if (!parsed) {
      return;
    }
    let payload: unknown;
    try {
      payload = JSON.parse(parsed.data);
    } catch {
      return;
    }
    if (parsed.event === "step") {
      handlers.onStep?.(payload as PythonLessonStepEvent);
    } else if (parsed.event === "done") {
      state.done = payload as PythonLessonResponse;
    } else if (parsed.event === "error") {
      const message = (payload as { message?: unknown }).message;
      state.error = typeof message === "string" && message ? message : "备课工作流流式响应出错";
    }
  };

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() ?? "";
    for (const block of blocks) {
      handleBlock(block);
    }
  }
  if (buffer.trim()) {
    handleBlock(buffer);
  }

  if (state.error) {
    throw new Error(state.error);
  }
  if (!state.done) {
    throw new Error("Python 备课工作流流式响应未返回结果");
  }
  return mapPythonLessonResponse(state.done, input, mode);
}
