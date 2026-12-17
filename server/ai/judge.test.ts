import assert from "node:assert/strict";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { randomUUID } from "node:crypto";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { clearRegisteredProviders, registerProvider } from "./gateway.js";
import { LlmJudgeError, runLlmJudge, type JudgeCriterion } from "./judge.js";
import { precheckTrainingMaterial } from "./precheck.js";
import { closeUsageStoreForTests } from "./usageStore.js";
import {
  createTrainingEvaluation,
  TRAINING_EVALUATION_RUBRIC_VERSION,
  TrainingEvaluationError
} from "../evaluationService.js";
import { SQLiteChatRepository } from "../storage/chatRepository.js";

const criteria: JudgeCriterion[] = [
  { name: "教学目标", description: "目标是否清晰、可观察、可评价。" },
  { name: "学情分析", description: "是否基于学生已有经验与困难给出支持。" }
];

function validJudgePayload(scores: [number, number] = [82, 74]) {
  return JSON.stringify({
    dimensions: [
      {
        name: "教学目标",
        score: scores[0],
        evidence: "原文写到能说出至少三种分数表示方法",
        comment: "目标可观察，但缺少评价方式。"
      },
      {
        name: "学情分析",
        score: scores[1],
        evidence: "原文写到学生容易把分母当成具体数量",
        comment: "关注了典型误区，但缺少差异化支持。"
      }
    ],
    diagnosis: ["目标可测，但学情支持策略偏少。"],
    suggestions: ["补充针对误区的追问设计。"],
    nextTask: "下一轮补充三种学生回答分支。"
  });
}

async function startMockServer(handler: (body: string, index: number) => string) {
  let callIndex = 0;
  const server = createServer(async (request: IncomingMessage, response: ServerResponse) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
    }
    const body = Buffer.concat(chunks).toString("utf8");
    const content = handler(body, callIndex);
    callIndex += 1;
    response.writeHead(200, { "content-type": "application/json" });
    response.end(
      JSON.stringify({
        choices: [{ message: { content } }],
        usage: { prompt_tokens: 20, completion_tokens: 10, total_tokens: 30 }
      })
    );
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") {
    throw new Error("mock server address unavailable");
  }
  return {
    url: `http://127.0.0.1:${address.port}`,
    calls: () => callIndex,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
      })
  };
}

function resetEnv() {
  process.env.LLM_USAGE_DB_PATH = path.join(
    os.tmpdir(),
    `yishixun-judge-usage-${randomUUID()}.db`
  );
  process.env.LLM_RETRY_BASE_MS = "1";
  process.env.LLM_RETRY_JITTER_MS = "0";
  process.env.LLM_RETRY_MAX_DELAY_MS = "5";
  process.env.LLM_FALLBACK_ORDER = "";
  process.env.LLM_JUDGE_PROVIDER = "judge-openai";
  delete process.env.LLM_JUDGE_FALLBACKS;
  delete process.env.QWEN_API_KEY;
  delete process.env.DASHSCOPE_API_KEY;
  delete process.env.AI_API_KEY;
  delete process.env.MINIMAX_API_KEY;
  delete process.env.MIMO_ANTHROPIC_API_KEY;
  delete process.env.OLLAMA_BASE_URL;
  clearRegisteredProviders();
  closeUsageStoreForTests();
}

function registerJudgeProvider(url: string) {
  registerProvider({
    id: "judge-openai",
    protocol: "openai",
    baseUrl: url,
    apiKey: "judge-key",
    model: "judge-model",
    path: "/v1/chat/completions"
  });
}

test("runLlmJudge parses structured rubric JSON and computes overall score", async () => {
  resetEnv();
  let capturedBody: Record<string, unknown> | undefined;
  const mock = await startMockServer((body) => {
    capturedBody = JSON.parse(body) as Record<string, unknown>;
    return validJudgePayload([82, 74]);
  });

  try {
    registerJudgeProvider(mock.url);
    const response = await runLlmJudge({
      task: "unit.judge",
      rubricVersion: "test-v1",
      system: "你是测试评委。",
      criteria,
      materialLabel: "测试材料",
      material: "学生能说出至少三种分数表示方法；学生容易把分母当成具体数量。",
      maxTokens: 256
    });

    assert.equal(response.result.overallScore, 78);
    assert.deepEqual(
      response.result.dimensions.map((item) => item.score),
      [82, 74]
    );
    assert.equal(response.result.dimensions[0]?.evidence, "原文写到能说出至少三种分数表示方法");
    assert.equal(response.meta.provider, "judge-openai");
    assert.equal(response.meta.model, "judge-model");
    assert.equal(response.meta.judgeAttempts, 1);
    assert.equal(response.meta.usage.totalTokens, 30);
    assert.equal(mock.calls(), 1);
    const userMessage = (capturedBody?.messages as Array<{ role: string; content: string }>).find(
      (message) => message.role === "user"
    );
    assert.match(userMessage?.content || "", /教学目标/);
    assert.match(userMessage?.content || "", /学情分析/);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("runLlmJudge repairs an invalid first output within two attempts", async () => {
  resetEnv();
  const mock = await startMockServer((_body, index) => {
    if (index === 0) {
      // 缺少 evidence 且 dimensions 不合法
      return JSON.stringify({ dimensions: [{ name: "教学目标", score: 60 }] });
    }
    return validJudgePayload([88, 79]);
  });

  try {
    registerJudgeProvider(mock.url);
    const response = await runLlmJudge({
      task: "unit.judge.repair",
      rubricVersion: "test-v1",
      system: "你是测试评委。",
      criteria,
      materialLabel: "测试材料",
      material: "测试内容"
    });

    assert.equal(response.meta.judgeAttempts, 2);
    assert.equal(mock.calls(), 2);
    assert.equal(response.result.dimensions[0]?.score, 88);
    assert.equal(response.meta.usage.totalTokens, 60);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("runLlmJudge throws invalid_output after two invalid outputs", async () => {
  resetEnv();
  const mock = await startMockServer(() => "这不是 JSON");

  try {
    registerJudgeProvider(mock.url);
    await assert.rejects(
      () =>
        runLlmJudge({
          task: "unit.judge.invalid",
          rubricVersion: "test-v1",
          system: "你是测试评委。",
          criteria,
          materialLabel: "测试材料",
          material: "测试内容"
        }),
      (error: unknown) => {
        assert.ok(error instanceof LlmJudgeError);
        assert.equal(error.code, "invalid_output");
        return true;
      }
    );
    assert.equal(mock.calls(), 2);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("createTrainingEvaluation scores come from the LLM judge (not keyword rules) and persist", async () => {
  resetEnv();
  const judgeScores = [83, 77, 91, 64, 59, 72];
  const dimensionNames = ["教学目标", "学情分析", "教学活动", "课堂互动", "反思改进", "师德育人"];
  const mock = await startMockServer(() =>
    JSON.stringify({
      dimensions: dimensionNames.map((name, index) => ({
        name,
        score: judgeScores[index],
        evidence: `材料第 ${index + 1} 段原文引用`,
        comment: `针对${name}的具体评语 ${index + 1}`
      })),
      diagnosis: ["整体结构完整，但课堂互动预案不足。"],
      suggestions: ["补充追问路径与差异化支持。"],
      nextTask: "下一轮补充三种学生回答分支。"
    })
  );

  const dbPath = path.join(os.tmpdir(), `yishixun-eval-${randomUUID()}.db`);
  try {
    registerJudgeProvider(mock.url);
    // 故意使用完全不含关键词规则的文本，验证分数不是规则算出来的
    const evaluation = await createTrainingEvaluation({
      conversationId: "conv-judge-test",
      trainingType: "教案诊断",
      messages: [
        {
          role: "user",
          content: "这是一段普通的教学记录文本，不包含任何关键词打分信号。"
        },
        {
          role: "assistant",
          content: "这是平台产出的普通文本，也没有评分关键词。"
        }
      ],
      citations: []
    });

    assert.deepEqual(
      evaluation.dimensions.map((item) => item.score),
      judgeScores
    );
    assert.deepEqual(
      evaluation.dimensions.map((item) => item.name),
      dimensionNames
    );
    assert.equal(evaluation.overallScore, Math.round(judgeScores.reduce((a, b) => a + b, 0) / 6));
    assert.equal(evaluation.dimensions[0]?.evidence, "材料第 1 段原文引用");
    assert.equal(evaluation.evaluator?.kind, "llm");
    assert.equal(evaluation.evaluator?.provider, "judge-openai");
    assert.equal(evaluation.evaluator?.model, "judge-model");
    assert.equal(evaluation.evaluator?.rubricVersion, TRAINING_EVALUATION_RUBRIC_VERSION);

    const repository = new SQLiteChatRepository(dbPath);
    await repository.saveConversation({
      conversationId: "conv-judge-test",
      title: "LLM 评委测试",
      trainingType: "教案诊断",
      messages: [
        { role: "user", content: "普通文本" },
        { role: "assistant", content: "普通产出" }
      ],
      knowledgeBaseIds: [],
      attachmentNames: [],
      artifacts: [],
      citations: []
    });
    await repository.saveEvaluation(evaluation);
    const loaded = repository.getEvaluation("conv-judge-test");
    assert.equal(loaded?.overallScore, evaluation.overallScore);
    assert.equal(loaded?.dimensions[0]?.evidence, "材料第 1 段原文引用");
    assert.equal(loaded?.evaluator?.provider, "judge-openai");
    assert.equal(loaded?.evaluator?.rubricVersion, TRAINING_EVALUATION_RUBRIC_VERSION);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("createTrainingEvaluation surfaces judge failures as TrainingEvaluationError", async () => {
  resetEnv();
  const mock = await startMockServer(() => "not a json");

  try {
    registerJudgeProvider(mock.url);
    await assert.rejects(
      () =>
        createTrainingEvaluation({
          conversationId: "conv-judge-fail",
          trainingType: "教案诊断",
          messages: [
            {
              role: "user",
              content: "本轮教案设计：围绕分数意义设计导入、探究与练习活动，并预设学生回答。"
            }
          ],
          citations: []
        }),
      (error: unknown) => {
        assert.ok(error instanceof TrainingEvaluationError);
        assert.equal(error.code, "invalid_output");
        return true;
      }
    );
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("precheckTrainingMaterial rejects empty, short and repetitive material with deterministic reasons", () => {
  const empty = precheckTrainingMaterial([]);
  assert.equal(empty.ok, false);
  if (!empty.ok) {
    assert.equal(empty.code, "invalid_input");
    assert.match(empty.reasons.join(""), /训练记录为空/);
  }

  const short = precheckTrainingMaterial([{ role: "user", content: "内容" }]);
  assert.equal(short.ok, false);
  if (!short.ok) {
    assert.match(short.reasons.join(""), /内容过短/);
    assert.equal(short.stats.meaningfulCharacters, 2);
  }

  const repetitive = precheckTrainingMaterial([
    { role: "user", content: "啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊啊" }
  ]);
  assert.equal(repetitive.ok, false);
  if (!repetitive.ok) {
    assert.match(repetitive.reasons.join(""), /重复度过高/);
  }

  const noUser = precheckTrainingMaterial([
    {
      role: "assistant",
      content: "本轮教案围绕分数意义设计了导入、探究、练习与课堂小结四个环节，并预设学生回答。"
    }
  ]);
  assert.equal(noUser.ok, false);
  if (!noUser.ok) {
    assert.match(noUser.reasons.join(""), /缺少教师\/学员的输入/);
  }

  const ok = precheckTrainingMaterial([
    {
      role: "user",
      content: "本轮教案围绕分数意义设计了导入、探究、练习与课堂小结四个环节，并预设学生回答。"
    },
    {
      role: "assistant",
      content: "平台根据教案生成了导入情境与两道探究问题，并补充了学生可能的回答分支。"
    }
  ]);
  assert.equal(ok.ok, true);
  if (ok.ok) {
    assert.equal(ok.stats.messageCount, 2);
    assert.ok(ok.stats.meaningfulCharacters >= 30);
    assert.ok(ok.stats.uniqueCharacterRatio >= 0.12);
  }
});

test("createTrainingEvaluation stops at precheck without calling the judge model", async () => {
  resetEnv();
  const mock = await startMockServer(() => validJudgePayload([80, 80]));

  try {
    registerJudgeProvider(mock.url);
    await assert.rejects(
      () =>
        createTrainingEvaluation({
          conversationId: "conv-precheck-short",
          trainingType: "教案诊断",
          messages: [{ role: "user", content: "太短" }],
          citations: []
        }),
      (error: unknown) => {
        assert.ok(error instanceof TrainingEvaluationError);
        assert.equal(error.code, "invalid_input");
        assert.match(error.message, /内容过短/);
        return true;
      }
    );
    assert.equal(mock.calls(), 0);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});

test("createTrainingEvaluation records precheck stats in evaluator metadata", async () => {
  resetEnv();
  const names = ["教学目标", "学情分析", "教学活动", "课堂互动", "反思改进", "师德育人"];
  const mock = await startMockServer(() =>
    JSON.stringify({
      dimensions: names.map((name) => ({
        name,
        score: 78,
        evidence: "材料原文引用",
        comment: "具体评语"
      })),
      diagnosis: ["结构完整但学情依据不足。"],
      suggestions: ["补充学生前测数据。"],
      nextTask: "补充学情前测再设计活动。"
    })
  );

  try {
    registerJudgeProvider(mock.url);
    const evaluation = await createTrainingEvaluation({
      conversationId: "conv-precheck-pass",
      trainingType: "教案诊断",
      messages: [
        {
          role: "user",
          content:
            "教学设计：通过分糖情境导入分数意义，安排折纸探究活动，预设学生把分母当成具体数量的误区。"
        },
        {
          role: "assistant",
          content: "已补充追问设计：为什么分母表示平均分成的份数，并给出评价方式建议。"
        }
      ],
      citations: []
    });

    assert.equal(evaluation.evaluator?.precheck?.messageCount, 2);
    assert.ok((evaluation.evaluator?.precheck?.meaningfulCharacters || 0) >= 30);
    assert.ok((evaluation.evaluator?.precheck?.uniqueCharacterRatio || 0) >= 0.12);
    assert.equal(mock.calls(), 1);
  } finally {
    await mock.close();
    clearRegisteredProviders();
  }
});
