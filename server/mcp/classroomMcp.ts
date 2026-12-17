import { McpServer } from "@modelcontextprotocol/server";
import * as z from "zod";
import type { ClassroomService } from "../classroom/classroomService.js";
import type { ClassroomState } from "../classroom/classroomTypes.js";
import type { StoredAgentRun } from "../ai/agentRunStore.js";
import type { LlmUsageSummary } from "../ai/usageStore.js";
import { syncPythonClassroomControl } from "../classroom/pythonClassroomRuntime.js";

/**
 * YiShiXun MCP Server：把虚拟课堂与知识检索能力以标准 MCP 工具暴露，
 * 让外部 Agent（Claude/Cursor/任意 MCP 客户端）可以查询课堂状态、读取最近互动、
 * 检索知识库，甚至暂停/调控模拟课堂。
 *
 * 复用应用内已有服务（ClassroomService / 知识检索 / 用量与轨迹存储），
 * 不引入第二套业务逻辑；通过 createMcpHandler + toNodeHandler 挂在 Express 的 /mcp。
 */

export type McpKnowledgeCitation = {
  id: string;
  documentName: string;
  knowledgeBaseName?: string;
  snippet: string;
  score: number;
};

export type ClassroomMcpDeps = {
  classroomService: Pick<
    ClassroomService,
    "listClassroomSessions" | "getClassroom" | "controlClassroom"
  >;
  searchKnowledge?: (options: {
    query: string;
    knowledgeBaseIds: string[];
    topK?: number;
  }) => Promise<McpKnowledgeCitation[]>;
  listAgentRuns?: (options?: { limit?: number; task?: string }) => StoredAgentRun[];
  getLlmUsageSummary?: (options?: { since?: string; recentLimit?: number }) => LlmUsageSummary;
};

export function createClassroomMcpServer(deps: ClassroomMcpDeps): McpServer {
  const server = new McpServer({
    name: "yishixun-classroom",
    version: "1.0.0"
  });

  server.registerTool(
    "list_classroom_sessions",
    {
      title: "列出虚拟课堂会话",
      description:
        "列出当前进程内所有虚拟课堂会话摘要（课题、学段、轮次、暂停状态、学生数）。",
      inputSchema: z.object({})
    },
    async () => jsonResult({ sessions: deps.classroomService.listClassroomSessions() })
  );

  server.registerTool(
    "get_classroom_state",
    {
      title: "读取课堂状态",
      description:
        "按 sessionId 读取虚拟课堂状态：课堂指标、当前环节、学生列表（含行为蓝图）、未处理课堂事件和调控指令。",
      inputSchema: z.object({
        sessionId: z.string().min(1).describe("虚拟课堂 sessionId")
      })
    },
    async ({ sessionId }) => {
      const state = deps.classroomService.getClassroom(sessionId);
      if (!state) {
        return jsonResult({ error: "not_found", message: "虚拟课堂会话不存在。" }, true);
      }
      return jsonResult(summarizeClassroomState(state));
    }
  );

  server.registerTool(
    "get_classroom_timeline",
    {
      title: "读取最近课堂互动",
      description:
        "读取指定虚拟课堂最近的教师发言、学生回应、课堂事件与观察提示，按时间顺序返回。",
      inputSchema: z.object({
        sessionId: z.string().min(1).describe("虚拟课堂 sessionId"),
        limit: z.number().int().min(1).max(50).optional().describe("返回最近多少条，默认 12")
      })
    },
    async ({ sessionId, limit }) => {
      const state = deps.classroomService.getClassroom(sessionId);
      if (!state) {
        return jsonResult({ error: "not_found", message: "虚拟课堂会话不存在。" }, true);
      }
      const count = limit ?? 12;
      return jsonResult({
        sessionId,
        totalItems: state.timeline.length,
        items: state.timeline.slice(-count).map((item) => ({
          role: item.role,
          speaker: item.speaker,
          content: item.content,
          eventType: item.eventType,
          studentId: item.studentId,
          answerQuality: item.answerQuality,
          timestamp: item.timestamp
        }))
      });
    }
  );

  server.registerTool(
    "control_classroom",
    {
      title: "调控虚拟课堂",
      description:
        "暂停/继续模拟课堂，或下达/清除调控指令（steer）。调控指令在下一轮教师发言起约束调度智能体与学生 Agent。",
      inputSchema: z.object({
        sessionId: z.string().min(1).describe("虚拟课堂 sessionId"),
        action: z
          .enum(["pause", "resume", "steer", "clear_steer"])
          .describe("pause 暂停 / resume 继续 / steer 下达指令 / clear_steer 清除全部指令"),
        instruction: z
          .string()
          .max(200)
          .optional()
          .describe("action=steer 时必填的调控指令，例如：让沉默学生更愿意举手")
      })
    },
    async ({ sessionId, action, instruction }) => {
      try {
        const { classroomState } = deps.classroomService.controlClassroom({
          sessionId,
          action,
          instruction
        });
        await syncPythonClassroomControl(sessionId, action, instruction).catch((error) => {
          console.warn(
            "[mcp] 同步课堂控制到 Python 运行时失败:",
            error instanceof Error ? error.message : error
          );
        });
        return jsonResult({
          sessionId: classroomState.sessionId,
          control: classroomState.control
        });
      } catch (error) {
        return jsonResult(
          {
            error: "control_failed",
            message: error instanceof Error ? error.message : "课堂控制失败。"
          },
          true
        );
      }
    }
  );

  server.registerTool(
    "search_knowledge",
    {
      title: "检索知识库",
      description:
        "检索本地/外部知识库中与教学主题相关的资料片段，用于备课、说课或课堂素材引用。",
      inputSchema: z.object({
        query: z.string().min(1).describe("检索关键词或问题"),
        knowledgeBaseIds: z
          .array(z.string())
          .optional()
          .describe("要检索的知识库 ID 列表；留空检索全部可用知识库"),
        topK: z.number().int().min(1).max(8).optional().describe("返回片段数量，默认 4")
      })
    },
    async ({ query, knowledgeBaseIds, topK }) => {
      if (!deps.searchKnowledge) {
        return jsonResult(
          { error: "not_available", message: "当前服务未启用知识库检索。" },
          true
        );
      }
      try {
        const citations = await deps.searchKnowledge({
          query,
          knowledgeBaseIds: knowledgeBaseIds || [],
          topK: topK ?? 4
        });
        return jsonResult({
          query,
          citations: citations.map((citation) => ({
            id: citation.id,
            documentName: citation.documentName,
            knowledgeBaseName: citation.knowledgeBaseName,
            snippet: citation.snippet,
            score: citation.score
          }))
        });
      } catch (error) {
        return jsonResult(
          {
            error: "search_failed",
            message: error instanceof Error ? error.message : "知识库检索失败。"
          },
          true
        );
      }
    }
  );

  if (deps.listAgentRuns) {
    server.registerTool(
      "list_agent_runs",
      {
        title: "查询智能体运行轨迹",
        description:
          "查询调度智能体的运行记录（工具调用次数、每步耗时与是否成功、token 用量），用于排查和可观测。",
        inputSchema: z.object({
          task: z.string().optional().describe("按任务过滤，例如 classroom.orchestrator"),
          limit: z.number().int().min(1).max(50).optional().describe("返回条数，默认 10")
        })
      },
      async ({ task, limit }) => {
        const runs = deps.listAgentRuns?.({ task, limit: limit ?? 10 }) || [];
        return jsonResult({
          runs: runs.map((run) => ({
            id: run.id,
            task: run.task,
            ok: run.ok,
            provider: run.provider,
            model: run.model,
            stoppedBy: run.stoppedBy,
            toolCallCount: run.toolCallCount,
            latencyMs: run.latencyMs,
            totalTokens: run.totalTokens,
            error: run.error,
            createdAt: run.createdAt
          }))
        });
      }
    );
  }

  if (deps.getLlmUsageSummary) {
    server.registerTool(
      "get_ai_usage",
      {
        title: "查询模型调用用量",
        description:
          "查询模型网关的 token 用量、分服务商/分任务统计、延迟分位数和最近错误，用于成本与稳定性观测。",
        inputSchema: z.object({
          since: z.string().optional().describe("ISO 时间或日期，只统计该时间之后的调用")
        })
      },
      async ({ since }) => {
        const summary = deps.getLlmUsageSummary?.({ since, recentLimit: 10 });
        return jsonResult({
          totals: summary?.totals,
          byProvider: summary?.byProvider,
          byTask: summary?.byTask,
          recentErrors: summary?.recentErrors
        });
      }
    );
  }

  return server;
}

function summarizeClassroomState(state: ClassroomState) {
  return {
    sessionId: state.sessionId,
    subject: state.subject,
    grade: state.grade,
    topic: state.topic,
    classType: state.classType,
    trainingGoal: state.trainingGoal,
    currentStage: state.currentStage,
    turnCount: state.turnCount,
    metrics: state.metrics,
    control: state.control || { mode: "running", directives: [] },
    students: state.students.map((student) => ({
      id: student.id,
      name: student.name,
      type: student.type,
      level: student.level,
      currentStatus: student.currentStatus,
      participationWillingness: student.participationWillingness,
      behaviorBlueprint: student.behaviorBlueprint
    })),
    openEvents: state.events
      .filter((event) => !event.handled)
      .map((event) => ({
        type: event.type,
        description: event.description,
        severity: event.severity
      }))
  };
}

function jsonResult(data: unknown, isError = false) {
  return {
    content: [
      {
        type: "text" as const,
        text: JSON.stringify(data)
      }
    ],
    ...(isError ? { isError: true } : {})
  };
}
