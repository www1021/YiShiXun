import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { ClassroomService } from "./classroomService.js";
import {
  buildClassroomStateSummary,
  isPythonAgentRuntime,
  pythonPlanToOrchestration,
  syncPythonClassroomControl
} from "./pythonClassroomRuntime.js";
import type { PythonClassroomTurnResponse } from "./pythonClassroomRuntime.js";

// 课堂回合会写 agent_runs；测试改用临时库，避免污染本地 data/agent-runs.db
process.env.AGENT_RUNS_DB_PATH = path.join(
  os.tmpdir(),
  `yishixun-classroom-runs-${randomUUID()}.db`
);

type CapturedRequest = { url: string; body: Record<string, unknown> };

async function startFakeAgentService(
  responder: (request: CapturedRequest) => unknown
): Promise<{ url: string; requests: CapturedRequest[]; close: () => Promise<void> }> {
  const requests: CapturedRequest[] = [];
  const server = createServer(async (request: IncomingMessage, response: ServerResponse) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    const raw = Buffer.concat(chunks).toString("utf8");
    const captured: CapturedRequest = {
      url: request.url || "",
      body: raw ? (JSON.parse(raw) as Record<string, unknown>) : {}
    };
    requests.push(captured);
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify(responder(captured)));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  return {
    url: `http://127.0.0.1:${address.port}`,
    requests,
    close: () => new Promise<void>((resolve) => server.close(() => resolve()))
  };
}

function buildPythonTurn(classroom: ReturnType<ClassroomService["createClassroom"]>): {
  sessionId: string;
  student: (typeof classroom.classroomState.students)[number];
  payload: PythonClassroomTurnResponse;
} {
  const student = classroom.classroomState.students[0];
  return {
    sessionId: classroom.sessionId,
    student,
    payload: {
      sessionId: classroom.sessionId,
      status: "completed",
      reason: null,
      plan: {
        responderIds: [student.id],
        events: [{ type: "time_risk", description: "剩余时间不足，可能讲不完练习环节" }],
        observerTips: ["Python 观察员提示"],
        reason: "学生状态适合回答",
        provider: "ollama",
        model: "qwen2.5:7b",
        stoppedBy: "completed",
        toolCallCount: 0,
        trace: []
      },
      reactions: [
        {
          studentId: student.id,
          studentName: student.name,
          studentType: student.type,
          content: "分数表示把整体平均分成若干份后取其中的几份。",
          eventType: "active_answer",
          answerQuality: "correct",
          questionKind: "concept",
          topicKeywords: ["分数", "意义"],
          agentReason: "根据行为蓝图主动回应",
          triggeredBy: "教师提问",
          generationMode: "llm",
          validationPassed: true,
          validationIssues: []
        }
      ],
      observerTips: ["Python 观察员提示"],
      trace: [
        { node: "retrieve", ok: true, latencyMs: 1.2, detail: "hits=1" },
        { node: "orchestrate", ok: true, latencyMs: 20.4, detail: "responders=1" },
        { node: "student_actor", ok: true, latencyMs: 30.1, detail: `${student.id} mode=llm` },
        { node: "observer", ok: true, latencyMs: 0, detail: "tips=1" }
      ],
      memoryRefs: [
        {
          studentId: student.id,
          studentName: student.name,
          studentType: student.type,
          memories: ["过往课堂中能主动补充关键结论"]
        }
      ],
      turnCount: 1,
      latencyMs: 58.9
    }
  };
}

test("state summary carries students, recent timeline and open events", () => {
  const service = new ClassroomService();
  const { classroomState } = service.createClassroom({
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义"
  });
  const summary = buildClassroomStateSummary(classroomState);
  assert.equal(summary.subject, "数学");
  assert.equal(summary.students.length, 5);
  assert.equal(summary.students[0].id, classroomState.students[0].id);
  assert.equal(summary.currentStage, classroomState.currentStage);
});

test("python runtime drives a classroom turn and reactions update node state", async () => {
  let captured: ReturnType<typeof buildPythonTurn> | undefined;
  let service: ClassroomService | undefined;
  const fake = await startFakeAgentService(() => {
    assert.ok(captured);
    return captured.payload;
  });
  const previousRuntime = process.env.AGENT_RUNTIME;
  const previousUrl = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_RUNTIME = "python";
  process.env.AGENT_SERVICE_URL = fake.url;
  try {
    assert.equal(isPythonAgentRuntime(), true);
    service = new ClassroomService();
    const classroom = service.createClassroom({
      subject: "数学",
      grade: "五年级",
      topic: "分数的意义"
    });
    captured = buildPythonTurn(classroom);

    const result = await service.teacherSpeak(classroom.sessionId, "谁能说说分数表示什么？");
    assert.equal(fake.requests.length, 1);
    assert.equal(fake.requests[0].url, "/agent/classroom/turn");
    const body = fake.requests[0].body;
    assert.equal(body.teacherText, "谁能说说分数表示什么？");
    assert.equal((body.state as Record<string, unknown>).topic, "分数的意义");
    assert.equal((body.action as Record<string, unknown>).actionType, "question");

    assert.equal(result.studentReactions.length, 1);
    assert.equal(result.studentReactions[0].studentId, captured.student.id);
    assert.equal(result.studentReactions[0].generationMode, "llm");
    assert.deepEqual(result.observerTips, ["Python 观察员提示"]);
    assert.ok(result.events.some((event) => event.type === "time_risk"));
    assert.equal(result.memoryRefs?.length, 1);
    assert.equal(result.memoryRefs?.[0].studentName, captured.student.name);
    assert.deepEqual(result.memoryRefs?.[0].memories, ["过往课堂中能主动补充关键结论"]);
    const updatedStudent = result.classroomState.students.find(
      (student) => student.id === captured?.student.id
    );
    assert.equal(updatedStudent?.currentStatus, "active");
    assert.ok(updatedStudent?.recentMemory[0]?.includes("分数表示把整体平均分"));
    const roles = result.classroomState.timeline.slice(-6).map((item) => item.role);
    assert.ok(roles.includes("teacher") && roles.includes("student"));
    assert.ok(roles.includes("observer"));
    assert.equal(result.classroomState.turnCount, 1);
  } finally {
    if (previousRuntime === undefined) {
      delete process.env.AGENT_RUNTIME;
    } else {
      process.env.AGENT_RUNTIME = previousRuntime;
    }
    if (previousUrl === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previousUrl;
    }
    await fake.close();
  }
});

test("python plan maps to node orchestration plan with trace steps", () => {
  let captured: ReturnType<typeof buildPythonTurn> | undefined;
  const service = new ClassroomService();
  const classroom = service.createClassroom({
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义"
  });
  captured = buildPythonTurn(classroom);
  const plan = pythonPlanToOrchestration(captured.payload);
  assert.ok(plan);
  assert.deepEqual(plan.responderIds, [captured.student.id]);
  assert.equal(plan.events[0].type, "time_risk");
  assert.equal(plan.observerTips[0], "Python 观察员提示");
  assert.equal(plan.provider, "ollama");
  assert.equal(plan.trace.length, 4);
  assert.equal(plan.trace[0].type, "tool");
  assert.equal(plan.trace[1].type, "llm");
  assert.equal(plan.trace[1].index, 1);
});

test("control actions are synced to the python runtime", async () => {
  const fake = await startFakeAgentService(() => ({ sessionId: "sess-1", control: {} }));
  const previousRuntime = process.env.AGENT_RUNTIME;
  const previousUrl = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_RUNTIME = "python";
  process.env.AGENT_SERVICE_URL = fake.url;
  try {
    await syncPythonClassroomControl("sess-1", "steer", "点名让沉默学生回答");
    assert.equal(fake.requests[0].url, "/agent/classroom/control");
    assert.deepEqual(fake.requests[0].body, {
      sessionId: "sess-1",
      action: "steer",
      instruction: "点名让沉默学生回答"
    });
  } finally {
    if (previousRuntime === undefined) {
      delete process.env.AGENT_RUNTIME;
    } else {
      process.env.AGENT_RUNTIME = previousRuntime;
    }
    if (previousUrl === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previousUrl;
    }
    await fake.close();
  }
});

test("unreachable python runtime falls back to the node classroom chain", async () => {
  const previousRuntime = process.env.AGENT_RUNTIME;
  const previousUrl = process.env.AGENT_SERVICE_URL;
  process.env.AGENT_RUNTIME = "python";
  process.env.AGENT_SERVICE_URL = "http://127.0.0.1:1";
  try {
    const service = new ClassroomService();
    const classroom = service.createClassroom({
      subject: "数学",
      grade: "五年级",
      topic: "分数的意义"
    });
    const result = await service.teacherSpeak(classroom.sessionId, "谁能说说分数表示什么？");
    assert.ok(result.teacherAction);
    assert.ok(Array.isArray(result.studentReactions));
    assert.equal(result.classroomState.turnCount, 1);
    assert.ok(result.classroomState.timeline.some((item) => item.role === "teacher"));
  } finally {
    if (previousRuntime === undefined) {
      delete process.env.AGENT_RUNTIME;
    } else {
      process.env.AGENT_RUNTIME = previousRuntime;
    }
    if (previousUrl === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previousUrl;
    }
  }
});
