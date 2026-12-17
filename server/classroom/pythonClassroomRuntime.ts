import { AgentServiceError, callAgentService, getAgentRuntimeMode } from "../agentClient.js";
import type {
  ClassroomControlAction,
  ClassroomEventType,
  ClassroomState,
  StudentAgent,
  StudentReaction,
  TeacherActionAnalysis
} from "./classroomTypes.js";
import type { AgentTraceStep } from "../ai/toolLoop.js";
import type { ClassroomOrchestrationPlan } from "./classroomOrchestratorAgent.js";

/**
 * Node BFF -> Python Agent Service（LangGraph）的课堂桥接层。
 *
 * 职责边界：
 * - Node 仍掌握课堂状态（学生、时间线、事件、指标、训练者控制与报告）；
 * - Python 负责「这一轮由谁回答、说什么、触发什么事件、给观察员什么提示」的智能体决策；
 * - 契约转换集中在本文件：Node ClassroomState -> Python stateSummary；
 *   Python plan/reactions -> Node ClassroomOrchestrationPlan / StudentReaction。
 */

export const DEFAULT_CLASSROOM_TIMEOUT_MS = 180000;
const DEFAULT_CONTROL_TIMEOUT_MS = 5000;

export function isPythonAgentRuntime(): boolean {
  return getAgentRuntimeMode() === "python";
}

function classroomTimeoutMs() {
  const configured = Number(process.env.AGENT_CLASSROOM_TIMEOUT_MS || "");
  return Number.isFinite(configured) && configured > 0
    ? configured
    : DEFAULT_CLASSROOM_TIMEOUT_MS;
}

export type ClassroomStateSummary = {
  subject: string;
  grade: string;
  topic: string;
  currentStage: string;
  difficulty: string;
  knowledgeBaseIds: string[];
  recentTimeline: Array<{ role: string; speaker: string; content: string }>;
  openEvents: Array<{ type: string; description: string }>;
  students: Array<{
    id: string;
    name: string;
    type: string;
    level: string;
    currentStatus: string;
    participationWillingness: number;
    personality: string;
    knowledgeFoundation: string;
    misconception: string;
    behaviorBlueprint?: StudentAgent["behaviorBlueprint"];
  }>;
};

export function buildClassroomStateSummary(state: ClassroomState): ClassroomStateSummary {
  return {
    subject: state.subject,
    grade: state.grade,
    topic: state.topic,
    currentStage: state.currentStage,
    difficulty: state.difficulty,
    knowledgeBaseIds: Array.isArray(state.knowledgeBaseIds) ? state.knowledgeBaseIds : [],
    recentTimeline: state.timeline.slice(-10).map((item) => ({
      role: item.role,
      speaker: item.speaker,
      content: item.content.slice(0, 160)
    })),
    openEvents: state.events
      .filter((event) => !event.handled)
      .slice(-5)
      .map((event) => ({
        type: event.type,
        description: event.description.slice(0, 120)
      })),
    students: state.students.map((student) => ({
      id: student.id,
      name: student.name,
      type: student.type,
      level: student.level,
      currentStatus: student.currentStatus,
      participationWillingness: student.participationWillingness,
      personality: student.personality,
      knowledgeFoundation: student.knowledgeFoundation,
      misconception: student.misconception,
      behaviorBlueprint: student.behaviorBlueprint
    }))
  };
}

export type PythonTraceStep = {
  node: string;
  ok: boolean;
  latencyMs: number;
  detail?: string;
};

export type PythonClassroomPlan = {
  responderIds?: string[];
  events?: Array<{ type: string; description: string }>;
  observerTips?: string[];
  reason?: string;
  provider?: string;
  model?: string;
  stoppedBy?: string;
  toolCallCount?: number;
  trace?: PythonTraceStep[];
};

export type PythonMemoryRef = {
  studentId: string;
  studentName: string;
  studentType: string;
  memories: string[];
};

export type PythonClassroomTurnResponse = {
  sessionId: string;
  status: string;
  reason?: string | null;
  plan: PythonClassroomPlan | null;
  reactions: StudentReaction[];
  observerTips: string[];
  trace: PythonTraceStep[];
  memoryRefs?: PythonMemoryRef[];
  turnCount: number;
  latencyMs: number;
};

export type PythonClassroomStartResponse = {
  sessionId: string;
  status: string;
  turnCount: number;
  control: { mode: string; directives: Array<{ id: string; instruction: string }> };
};

export async function startPythonClassroomSession(input: {
  sessionId: string;
  state: ClassroomState;
}): Promise<PythonClassroomStartResponse> {
  return callAgentService<PythonClassroomStartResponse>("/agent/classroom/session", {
    method: "POST",
    body: {
      sessionId: input.sessionId,
      control: input.state.control,
      state: buildClassroomStateSummary(input.state)
    },
    timeoutMs: DEFAULT_CONTROL_TIMEOUT_MS
  });
}

export async function runPythonClassroomTurn(input: {
  state: ClassroomState;
  teacherText: string;
  action: TeacherActionAnalysis;
  targetStudentId?: string;
}): Promise<PythonClassroomTurnResponse> {
  const { state, teacherText, action, targetStudentId } = input;
  const response = await callAgentService<PythonClassroomTurnResponse>("/agent/classroom/turn", {
    method: "POST",
    body: {
      sessionId: state.sessionId,
      teacherText,
      action,
      state: buildClassroomStateSummary(state),
      control: state.control,
      targetStudentId: targetStudentId ?? null
    },
    timeoutMs: classroomTimeoutMs()
  });
  if (!response || typeof response !== "object") {
    throw new AgentServiceError("agent-service returned an empty classroom turn");
  }
  return {
    ...response,
    reactions: Array.isArray(response.reactions) ? response.reactions : [],
    observerTips: Array.isArray(response.observerTips) ? response.observerTips : [],
    trace: Array.isArray(response.trace) ? response.trace : [],
    memoryRefs: Array.isArray(response.memoryRefs) ? response.memoryRefs : []
  };
}

const KNOWN_EVENT_TYPES: ClassroomEventType[] = [
  "wrong_answer",
  "no_response",
  "off_topic",
  "discipline_issue",
  "time_risk"
];

function toAgentTraceSteps(
  steps: PythonTraceStep[],
  provider?: string,
  model?: string
): AgentTraceStep[] {
  return steps.map((step, index) => ({
    index,
    type: step.node === "retrieve" ? "tool" : "llm",
    ok: step.ok !== false,
    latencyMs: Number.isFinite(step.latencyMs) ? step.latencyMs : 0,
    provider,
    model,
    toolName: step.node === "retrieve" ? "rag_search" : undefined,
    resultPreview: step.detail ? `${step.node}: ${step.detail}`.slice(0, 200) : step.node
  }));
}

export function pythonPlanToOrchestration(
  turn: PythonClassroomTurnResponse
): ClassroomOrchestrationPlan | undefined {
  if (!turn.plan || turn.status !== "completed") {
    return undefined;
  }
  const plan = turn.plan;
  const trace = turn.trace.length ? turn.trace : plan.trace || [];
  const events = (plan.events || [])
    .filter((event) => KNOWN_EVENT_TYPES.includes(event.type as ClassroomEventType))
    .map((event) => ({
      type: event.type as ClassroomEventType,
      description: event.description
    }));
  const tips = turn.observerTips.length ? turn.observerTips : plan.observerTips || [];
  return {
    responderIds: Array.isArray(plan.responderIds) ? plan.responderIds : [],
    events,
    observerTips: tips.slice(0, 2),
    reason: plan.reason,
    trace: toAgentTraceSteps(trace, plan.provider, plan.model),
    stoppedBy: plan.stoppedBy || "completed",
    toolCallCount: plan.toolCallCount ?? 0,
    provider: plan.provider,
    model: plan.model
  };
}

export async function syncPythonClassroomControl(
  sessionId: string,
  action: ClassroomControlAction,
  instruction?: string
): Promise<void> {
  if (!isPythonAgentRuntime()) {
    return;
  }
  await callAgentService("/agent/classroom/control", {
    method: "POST",
    body: {
      sessionId,
      action,
      instruction: instruction ?? null
    },
    timeoutMs: DEFAULT_CONTROL_TIMEOUT_MS
  });
}
