import { hasConfiguredChatProvider } from "../ai/gateway.js";
import { resolveSystemPrompt } from "../ai/prompts.js";
import { recordAgentRun } from "../ai/agentRunStore.js";
import { runToolAgent, type AgentTraceStep, type AgentTool } from "../ai/toolLoop.js";
import { classroomLlmTimeoutMs } from "./llmProvider.js";
import type {
  ClassroomEventType,
  ClassroomState,
  TeacherActionAnalysis
} from "./classroomTypes.js";

/**
 * 模拟课堂调度智能体（Orchestrator）。
 *
 * 与旧版「规则直接决定」的区别：谁回答、是否触发课堂事件、是否给观察提示
 * 由 LLM 通过工具调用自主决定；工具内部做确定性的参数校验与状态约束
 * （只能选名单内学生、事件不重复、每轮上限），模型调用结果会写入 agent_runs 轨迹表。
 * 未配置模型或调用失败时由 ClassroomService 回退到原有规则引擎。
 */

export type OrchestratedClassroomEvent = {
  type: ClassroomEventType;
  description: string;
};

export type ClassroomOrchestrationPlan = {
  responderIds: string[];
  events: OrchestratedClassroomEvent[];
  observerTips: string[];
  reason?: string;
  trace: AgentTraceStep[];
  stoppedBy: string;
  toolCallCount: number;
  provider?: string;
  model?: string;
};

export type ClassroomOrchestrationInput = {
  state: ClassroomState;
  teacherText: string;
  action: TeacherActionAnalysis;
  /** 被点名场景只允许该学生回答 */
  targetStudentId?: string;
  openEventTypes?: ClassroomEventType[];
  timeoutMsPerStep?: number;
  maxSteps?: number;
};

const EVENT_TYPES: ClassroomEventType[] = [
  "wrong_answer",
  "no_response",
  "off_topic",
  "discipline_issue",
  "time_risk"
];

export async function planClassroomTurnWithAgent(
  input: ClassroomOrchestrationInput
): Promise<ClassroomOrchestrationPlan | undefined> {
  if (!hasConfiguredChatProvider()) {
    return undefined;
  }

  const { state, teacherText, action, targetStudentId } = input;
  const openEventTypes = input.openEventTypes || [];
  const studentsById = new Map(state.students.map((student) => [student.id, student]));

  const responderIds: string[] = [];
  const events: OrchestratedClassroomEvent[] = [];
  const observerTips: string[] = [];
  let reason: string | undefined;

  const availableStudents = state.students
    .map((student) => {
      const triggers = student.behaviorBlueprint?.triggers.length
        ? `，触发=${student.behaviorBlueprint.triggers.slice(0, 2).join("/")}`
        : "";
      return `${student.id}（${student.name}，${student.type}，${student.level}，状态${student.currentStatus}，发言意愿${student.participationWillingness}${triggers}）`;
    })
    .join("；");
  const steerDirectives = (state.control?.directives || []).map(
    (item) => item.instruction
  );

  const tools: AgentTool[] = [
    {
      name: "select_responders",
      description:
        "选择本轮要回应教师的学生（1–3 名）。仅在教师提问、追问或组织互动时调用；问候、纪律管理、总结等可以不调用。",
      parameters: {
        type: "object",
        properties: {
          studentIds: {
            type: "array",
            items: { type: "string" },
            minItems: 1,
            maxItems: 3
          },
          reason: { type: "string", maxLength: 120 }
        },
        required: ["studentIds"],
        additionalProperties: false
      },
      execute: (toolInput) => {
        if (responderIds.length > 0) {
          throw new Error("每轮只能调用一次 select_responders");
        }
        if (targetStudentId) {
          throw new Error(
            `本轮已点名 ${targetStudentId}，只能由其本人回答`
          );
        }
        const ids = toolInput.studentIds as string[];
        const selected: string[] = [];
        for (const id of ids) {
          if (!studentsById.has(id)) {
            throw new Error(`未知学生 ID「${id}」，可选：${availableStudents}`);
          }
          if (!selected.includes(id)) {
            selected.push(id);
          }
        }
        if (selected.length === 0) {
          throw new Error("至少选择一名学生");
        }
        responderIds.push(...selected.slice(0, 3));
        reason = typeof toolInput.reason === "string" ? toolInput.reason.trim() : undefined;
        return {
          selected: responderIds.map((id) => ({
            id,
            name: studentsById.get(id)?.name
          }))
        };
      }
    },
    {
      name: "trigger_classroom_event",
      description:
        "在本轮触发一个课堂事件（仅当教师行为或课堂状态确实需要时调用，每轮最多一个，且不能与已存在未处理事件重复）。",
      parameters: {
        type: "object",
        properties: {
          type: { type: "string", enum: EVENT_TYPES },
          description: { type: "string", minLength: 6, maxLength: 120 }
        },
        required: ["type", "description"],
        additionalProperties: false
      },
      execute: (toolInput) => {
        const eventType = toolInput.type as ClassroomEventType;
        if (events.length >= 1) {
          throw new Error("每轮最多触发一个课堂事件");
        }
        if (openEventTypes.includes(eventType)) {
          throw new Error(`事件类型 ${eventType} 已有未处理项，不要重复触发`);
        }
        const description = (toolInput.description as string).trim();
        events.push({ type: eventType, description });
        return { queued: eventType, description };
      }
    },
    {
      name: "add_observer_tip",
      description:
        "向教师追加一条即时、具体、可操作的课堂观察提示（最多 2 条，每条不超过 60 字）。",
      parameters: {
        type: "object",
        properties: {
          tip: { type: "string", minLength: 6, maxLength: 80 }
        },
        required: ["tip"],
        additionalProperties: false
      },
      execute: (toolInput) => {
        if (observerTips.length >= 2) {
          throw new Error("每轮最多添加两条观察提示");
        }
        const tip = (toolInput.tip as string).trim();
        if (observerTips.includes(tip)) {
          throw new Error("提示内容重复，请换一条更具体的建议");
        }
        observerTips.push(tip);
        return { accepted: true, count: observerTips.length };
      }
    }
  ];

  const system = await resolveSystemPrompt("orchestrator");

  const prompt = [
    `课题：${state.subject}／${state.grade}／${state.topic}`,
    `当前环节：${state.currentStage}，第 ${state.turnCount + 1} 轮`,
    `课堂指标：参与度${state.metrics.participation}，理解度${state.metrics.understanding}，纪律${state.metrics.discipline}，进度${state.metrics.progress}，互动质量${state.metrics.interactionQuality}`,
    `教师本轮发言：${teacherText}`,
    `教师行为分析：类型 ${action.actionType}，提问类型 ${action.questionKind}，明确度 ${action.specificity}，关注点 ${action.contentFocus || "未识别"}`,
    `班级学生（id）：${availableStudents || "暂无学生"}`,
    targetStudentId
      ? `注意：本轮已点名 ${targetStudentId}，只能由其回答，不要调用 select_responders 选其他人。`
      : "",
    openEventTypes.length
      ? `当前未处理课堂事件类型：${openEventTypes.join("、")}`
      : "当前没有未处理的课堂事件。",
    steerDirectives.length
      ? `训练者调控指令（最高优先级，必须落实）：\n${steerDirectives.map((item, index) => `${index + 1}. ${item}`).join("\n")}`
      : ""
  ]
    .filter(Boolean)
    .join("\n");

  try {
    const run = await runToolAgent({
      task: "classroom.orchestrator",
      system,
      prompt,
      tools,
      maxSteps: input.maxSteps ?? 4,
      maxTokensPerStep: 800,
      timeoutMsPerStep: input.timeoutMsPerStep ?? classroomLlmTimeoutMs(6000)
    });

    try {
      recordAgentRun({
        task: "classroom.orchestrator",
        provider: run.provider,
        model: run.model,
        ok: true,
        stoppedBy: run.stoppedBy,
        steps: run.steps,
        toolCallCount: run.toolCallCount,
        promptTokens: run.usage.promptTokens,
        completionTokens: run.usage.completionTokens,
        totalTokens: run.usage.totalTokens,
        latencyMs: run.latencyMs
      });
    } catch (storeError) {
      console.warn(
        "[classroom-agents] 轨迹写入失败:",
        storeError instanceof Error ? storeError.message : storeError
      );
    }

    return {
      responderIds,
      events,
      observerTips,
      reason,
      trace: run.steps,
      stoppedBy: run.stoppedBy,
      toolCallCount: run.toolCallCount,
      provider: run.provider,
      model: run.model
    };
  } catch (error) {
    try {
      recordAgentRun({
        task: "classroom.orchestrator",
        ok: false,
        stoppedBy: "error",
        steps: [],
        toolCallCount: 0,
        promptTokens: 0,
        completionTokens: 0,
        totalTokens: 0,
        latencyMs: 0,
        error: error instanceof Error ? error.message : String(error)
      });
    } catch {
      // 轨迹表写入失败不影响主流程降级
    }
    throw error;
  }
}

export const CLASSROOM_EVENT_SEVERITY: Record<ClassroomEventType, "low" | "medium" | "high"> = {
  wrong_answer: "medium",
  no_response: "medium",
  off_topic: "low",
  discipline_issue: "high",
  time_risk: "medium"
};
