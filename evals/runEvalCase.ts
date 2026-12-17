import "dotenv/config";
import { createTrainingEvaluation, TrainingEvaluationError } from "../server/evaluationService.js";
import type { TrainingType } from "../server/storage/chatRepository.js";
import { createClassroomState } from "../server/classroom/classroomGenerator.js";
import { analyzeTeacherAction } from "../server/classroom/teacherActionAnalyzer.js";
import { planClassroomTurnWithAgent } from "../server/classroom/classroomOrchestratorAgent.js";
import { runToolAgent } from "../server/ai/toolLoop.js";

/**
 * promptfoo 自定义 provider 的实际执行脚本：
 * 不复制业务逻辑，直接调用生产代码路径（createTrainingEvaluation / planClassroomTurnWithAgent），
 * 因此评测的是真实的规则预检 + 网关 + LLM 评委 / 工具循环，而不是另写一份 prompt。
 *
 * 由 evals/providers/yishixunProvider.mjs 通过 stdin 传入 JSON，stdout 输出 JSON。
 */

type EvalCaseInput = {
  mode?: "judge" | "orchestrator" | "rag" | "tool";
  trainingType?: TrainingType;
  material?: string;
  subject?: string;
  grade?: string;
  topic?: string;
  teacherText?: string;
  targetStudentType?: string;
  steerDirective?: string;
  preexistingEventTypes?: string[];
  query?: string;
  toolPrompt?: string;
};

async function readStdin() {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function runJudge(input: EvalCaseInput) {
  const trainingType = input.trainingType || "教案诊断";
  const material = input.material || "";

  try {
    const evaluation = await createTrainingEvaluation({
      conversationId: `promptfoo_${Date.now()}`,
      trainingType,
      messages: [{ role: "user", content: material }],
      citations: []
    });

    return {
      ok: true,
      trainingType,
      overallScore: evaluation.overallScore,
      dimensions: evaluation.dimensions,
      diagnosis: evaluation.diagnosis,
      suggestions: evaluation.suggestions,
      nextTask: evaluation.nextTask,
      evaluator: evaluation.evaluator
        ? {
            provider: evaluation.evaluator.provider,
            model: evaluation.evaluator.model,
            rubricVersion: evaluation.evaluator.rubricVersion,
            judgeAttempts: evaluation.evaluator.judgeAttempts,
            precheck: evaluation.evaluator.precheck,
            usage: evaluation.evaluator.usage
          }
        : undefined
    };
  } catch (error) {
    if (error instanceof TrainingEvaluationError) {
      return { ok: false, code: error.code, message: error.message };
    }
    return {
      ok: false,
      code: "unexpected_error",
      message: error instanceof Error ? error.message : String(error)
    };
  }
}

async function runOrchestrator(input: EvalCaseInput) {
  const state = createClassroomState({
    subject: input.subject || "数学",
    grade: input.grade || "五年级",
    topic: input.topic || "分数的意义",
    classType: "普通班",
    trainingGoal: "提问训练",
    difficulty: "普通"
  });
  const teacherText = input.teacherText || "同学们想一想，为什么分母表示平均分成的份数？";
  const action = analyzeTeacherAction(teacherText, state);
  const targetStudent = input.targetStudentType
    ? state.students.find((student) => student.type === input.targetStudentType)
    : undefined;
  if (input.steerDirective) {
    state.control = {
      mode: "running",
      directives: [
        {
          id: `steer_eval_${Date.now()}`,
          instruction: input.steerDirective,
          createdAt: Date.now()
        }
      ]
    };
  }
  if (input.preexistingEventTypes?.length) {
    state.events = input.preexistingEventTypes
      .filter((type): type is (typeof state.events)[number]["type"] =>
        ["wrong_answer", "no_response", "off_topic", "discipline_issue", "time_risk"].includes(type)
      )
      .map((type, index) => ({
        id: `evt_eval_${index}`,
        type,
        description: `评测预置的未处理事件：${type}`,
        severity: type === "discipline_issue" ? "high" : type === "off_topic" ? "low" : "medium",
        handled: false,
        timestamp: Date.now(),
        sourceAgent: "课堂事件Agent"
      }));
  }

  try {
    const plan = await planClassroomTurnWithAgent({
      state,
      teacherText,
      action,
      targetStudentId: targetStudent?.id,
      openEventTypes: state.events.filter((event) => !event.handled).map((event) => event.type),
      maxSteps: 4
    });
    if (!plan) {
      return {
        ok: false,
        code: "agent_unavailable",
        message: "未配置模型服务商，orchestrator 未执行。"
      };
    }
    return {
      ok: true,
      availableStudentTypes: state.students.map((student) => student.type),
      targetStudentId: targetStudent?.id,
      directivesApplied: (state.control?.directives || []).map((item) => item.instruction),
      openEventTypes: state.events.filter((event) => !event.handled).map((event) => event.type),
      responderIds: plan.responderIds,
      responderNames: plan.responderIds.map(
        (id) => state.students.find((student) => student.id === id)?.name || id
      ),
      availableStudentIds: state.students.map((student) => student.id),
      events: plan.events,
      observerTips: plan.observerTips,
      reason: plan.reason,
      toolCallCount: plan.toolCallCount,
      stoppedBy: plan.stoppedBy,
      provider: plan.provider,
      model: plan.model,
      trace: plan.trace.map((step) => ({
        type: step.type,
        ok: step.ok,
        toolName: step.toolName,
        toolCalls: step.toolCalls,
        error: step.error
      }))
    };
  } catch (error) {
    return {
      ok: false,
      code: "orchestrator_error",
      message: error instanceof Error ? error.message : String(error)
    };
  }
}

async function runRag(input: EvalCaseInput) {
  const baseUrl = (process.env.AGENT_SERVICE_URL || "http://127.0.0.1:8790").replace(/\/+$/, "");
  try {
    const response = await fetch(`${baseUrl}/rag/search`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ query: input.query || "", topK: 5 })
    });
    const data = (await response.json()) as {
      refused?: boolean;
      reason?: string;
      citations?: Array<{
        documentName?: string;
        headingPath?: string;
        score?: number;
        denseScore?: number;
        snippet?: string;
      }>;
      debug?: { topDenseScore?: number; bm25Hits?: number; denseHits?: number };
      latencyMs?: number;
      detail?: unknown;
    };
    if (!response.ok) {
      return {
        ok: false,
        code: "rag_http_error",
        status: response.status,
        message: typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)
      };
    }
    return {
      ok: true,
      refused: Boolean(data.refused),
      reason: data.reason,
      citations: (data.citations || []).map((citation) => ({
        documentName: citation.documentName,
        headingPath: citation.headingPath,
        score: citation.score,
        denseScore: citation.denseScore,
        snippet: (citation.snippet || "").slice(0, 120)
      })),
      debug: data.debug,
      latencyMs: data.latencyMs
    };
  } catch (error) {
    return {
      ok: false,
      code: "rag_unreachable",
      message: error instanceof Error ? error.message : String(error)
    };
  }
}

async function runTool(input: EvalCaseInput) {
  try {
    const result = await runToolAgent({
      task: "tool_eval",
      system:
        "你是算术助手。凡是涉及计算的问题，必须先调用 calculator 工具，不得心算；拿到工具结果后用一句中文给出最终答案。",
      prompt: input.toolPrompt || "请用 calculator 工具计算 12345 * 6789 的结果。",
      tools: [
        {
          name: "calculator",
          description: "计算只含数字、括号与 + - * / 的算术表达式",
          parameters: {
            type: "object",
            properties: { expression: { type: "string", description: "算术表达式" } },
            required: ["expression"]
          },
          execute: (args) => {
            const expression = String(args.expression || "").trim();
            if (!/^[\d\s+\-*/().]+$/.test(expression) || expression.length > 80) {
              throw new Error("表达式只允许数字、括号与四则运算符");
            }
            const value = Function(`"use strict"; return (${expression});`)();
            return { expression, value: Number(value) };
          }
        }
      ],
      maxSteps: 3,
      maxTokensPerStep: 400,
      timeoutMsPerStep: 30000
    });
    return {
      ok: result.stoppedBy === "completed",
      finalText: result.finalText,
      toolCallCount: result.toolCallCount,
      stoppedBy: result.stoppedBy,
      stepCount: result.steps.length,
      toolSteps: result.steps
        .filter((step) => step.type === "tool")
        .map((step) => ({ ok: step.ok, toolName: step.toolName, error: step.error })),
      provider: result.provider,
      model: result.model
    };
  } catch (error) {
    return {
      ok: false,
      code: "tool_agent_error",
      message: error instanceof Error ? error.message : String(error)
    };
  }
}

async function main() {
  const raw = await readStdin();
  const input = JSON.parse(raw || "{}") as EvalCaseInput;
  const result =
    input.mode === "orchestrator"
      ? await runOrchestrator(input)
      : input.mode === "rag"
        ? await runRag(input)
        : input.mode === "tool"
          ? await runTool(input)
          : await runJudge(input);
  process.stdout.write(JSON.stringify(result));
}

main().catch((error) => {
  process.stdout.write(
    JSON.stringify({
      ok: false,
      code: "script_error",
      message: error instanceof Error ? error.message : String(error)
    })
  );
  process.exitCode = 0;
});
