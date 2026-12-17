import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { clearRegisteredProviders, registerProvider } from "../ai/gateway.js";
import { closeUsageStoreForTests } from "../ai/usageStore.js";
import { closeAgentRunStoreForTests } from "../ai/agentRunStore.js";
import { ClassroomService, ClassroomServiceError } from "./classroomService.js";
import { analyzeTeacherAction } from "./teacherActionAnalyzer.js";
import { planClassroomTurnWithAgent } from "./classroomOrchestratorAgent.js";

function resetEnv() {
  process.env.LLM_USAGE_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-control-usage-${randomUUID()}.db`
  );
  process.env.AGENT_RUNS_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-control-runs-${randomUUID()}.db`
  );
  process.env.LLM_FALLBACK_ORDER = "";
  delete process.env.QWEN_API_KEY;
  delete process.env.DASHSCOPE_API_KEY;
  delete process.env.AI_API_KEY;
  delete process.env.MINIMAX_API_KEY;
  delete process.env.MIMO_ANTHROPIC_API_KEY;
  delete process.env.OLLAMA_BASE_URL;
  clearRegisteredProviders();
  closeUsageStoreForTests();
  closeAgentRunStoreForTests();
}

test("students carry behavior blueprints and classroom starts with running control state", () => {
  const service = new ClassroomService();
  const { classroomState } = service.createClassroom({
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义"
  });

  assert.equal(classroomState.students.length, 5);
  for (const student of classroomState.students) {
    assert.ok(student.behaviorBlueprint?.goal, `${student.name} missing goal`);
    assert.ok((student.behaviorBlueprint?.triggers.length || 0) >= 1);
    assert.ok(student.behaviorBlueprint?.responseStyle);
    assert.ok(student.behaviorBlueprint?.interruptPolicy);
  }
  assert.equal(classroomState.control?.mode, "running");
  assert.deepEqual(classroomState.control?.directives, []);
});

test("pause blocks teacher speech, resume restores, and steer directives are validated and limited", async () => {
  const service = new ClassroomService();
  const { sessionId } = service.createClassroom({
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义"
  });

  const paused = service.controlClassroom({ sessionId, action: "pause" });
  assert.equal(paused.classroomState.control?.mode, "paused");
  assert.match(
    paused.classroomState.timeline.at(-1)?.content || "",
    /暂停了虚拟课堂/
  );

  await assert.rejects(
    () => service.teacherSpeak(sessionId, "同学们好，我们开始上课。"),
    (error: unknown) => {
      assert.ok(error instanceof ClassroomServiceError);
      assert.equal(error.status, 409);
      assert.match(error.message, /课堂已暂停/);
      return true;
    }
  );
  await assert.rejects(
    () =>
      service.classroomAction({
        sessionId,
        actionType: "start_group_activity"
      }),
    /课堂已暂停/
  );

  const resumed = service.controlClassroom({ sessionId, action: "resume" });
  assert.equal(resumed.classroomState.control?.mode, "running");

  assert.throws(
    () =>
      service.controlClassroom({
        sessionId,
        action: "steer",
        instruction: "   "
      }),
    /调控指令不能为空/
  );
  assert.throws(
    () =>
      service.controlClassroom({
        sessionId,
        action: "steer",
        instruction: "长".repeat(201)
      }),
    /不能超过 200 字/
  );

  const steered = service.controlClassroom({
    sessionId,
    action: "steer",
    instruction: "让沉默型学生更愿意举手"
  });
  assert.equal(steered.classroomState.control?.directives.length, 1);
  assert.match(
    steered.classroomState.timeline.at(-1)?.content || "",
    /调控指令：让沉默型学生更愿意举手/
  );

  for (let index = 0; index < 4; index += 1) {
    service.controlClassroom({
      sessionId,
      action: "steer",
      instruction: `第 ${index + 2} 条调控指令`
    });
  }
  assert.equal(service.getClassroom(sessionId)?.control?.directives.length, 5);
  assert.throws(
    () =>
      service.controlClassroom({
        sessionId,
        action: "steer",
        instruction: "第六条"
      }),
    /最多保留 5 条/
  );

  const cleared = service.controlClassroom({ sessionId, action: "clear_steer" });
  assert.equal(cleared.classroomState.control?.directives.length, 0);
});

test("restoreClassroom fills blueprints and control state for legacy snapshots", () => {
  const service = new ClassroomService();
  const { classroomState } = service.createClassroom({
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义"
  });
  const legacy = {
    ...classroomState,
    control: undefined,
    students: classroomState.students.map((student) => {
      const { behaviorBlueprint: _blueprint, ...rest } = student;
      return rest;
    })
  };

  const { classroomState: restored } = service.restoreClassroom(legacy);
  assert.equal(restored.control?.mode, "running");
  assert.deepEqual(restored.control?.directives, []);
  assert.ok(restored.students.every((student) => Boolean(student.behaviorBlueprint)));
});

test("orchestrator prompt receives steer directives and student blueprint triggers", async () => {
  resetEnv();
  const bodies: Array<Record<string, unknown>> = [];
  const server = createServer(async (request: IncomingMessage, response: ServerResponse) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    bodies.push(JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>);
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        choices: [{ message: { content: "本轮无需调度工具。" } }],
        usage: { prompt_tokens: 50, completion_tokens: 10, total_tokens: 60 }
      })
    );
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address !== "string");

  try {
    registerProvider({
      id: "qwen",
      protocol: "openai",
      baseUrl: `http://127.0.0.1:${address.port}`,
      apiKey: "test-key",
      model: "control-test-model",
      path: "/v1/chat/completions"
    });
    const service = new ClassroomService();
    const { sessionId } = service.createClassroom({
      subject: "数学",
      grade: "五年级",
      topic: "分数的意义"
    });
    service.controlClassroom({
      sessionId,
      action: "steer",
      instruction: "让沉默型学生更愿意举手"
    });
    const state = service.getClassroom(sessionId)!;
    const teacherText = "为什么分母表示平均分成的份数？";
    const plan = await planClassroomTurnWithAgent({
      state,
      teacherText,
      action: analyzeTeacherAction(teacherText, state),
      maxSteps: 1
    });

    assert.ok(plan);
    const requestText = JSON.stringify(bodies[0]);
    assert.match(requestText, /让沉默型学生更愿意举手/);
    assert.match(requestText, /触发=/);
    assert.match(requestText, /最高优先级/);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
    clearRegisteredProviders();
  }
});
