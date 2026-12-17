import { callAgentService } from "./agentClient.js";
import type { LessonPlanDraft, LessonPlanInput, LessonPlanSection } from "./lessonPlanService.js";

/**
 * Node BFF -> Python 备课工作流（LangGraph：retrieve → draft → critic → revise）的契约适配。
 * Python 负责检索、生成、评审与修订闭环；Node 把结果映射回现有 LessonPlanDraft，
 * 后续诊断、对比、导出逻辑保持不变。
 */

export const DEFAULT_LESSON_TIMEOUT_MS = 180000;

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

export type PythonLessonResponse = {
  draft?: PythonLessonDraft;
  draftSource?: string;
  critique?: PythonLessonCritique;
  critiques?: PythonLessonCritique[];
  knowledge?: Array<{ documentName?: string }>;
  revisionCount?: number;
  stoppedBy?: string;
  trace?: LessonTraceStep[];
  provider?: string;
  model?: string;
  latencyMs?: number;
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
};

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
  input: LessonPlanInput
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
  const sourceNote = [
    response.draft?.sourceNote?.trim() || "由 Python LangGraph 备课工作流生成。",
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
      workflowLatencyMs: response.latencyMs
    }
  };
}

export async function runPythonLessonWorkflow(
  input: LessonPlanInput
): Promise<{ draft: LessonPlanDraft; meta: LessonWorkflowMeta }> {
  const response = await callAgentService<PythonLessonResponse>("/agent/lesson/draft", {
    method: "POST",
    body: {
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
      maxRevisions: 1,
      qualityThreshold: 80
    },
    timeoutMs: lessonTimeoutMs()
  });
  return mapPythonLessonResponse(response || {}, input);
}
