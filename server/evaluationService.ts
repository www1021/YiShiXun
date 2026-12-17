import { randomUUID } from "node:crypto";
import {
  LlmJudgeError,
  runLlmJudge,
  type JudgeCriterion
} from "./ai/judge.js";
import { precheckTrainingMaterial } from "./ai/precheck.js";
import type {
  StoredChatMessage,
  StoredCitation,
  TrainingEvaluation,
  TrainingType
} from "./storage/chatRepository.js";

export const TRAINING_EVALUATION_RUBRIC_VERSION = "llm-judge-rubric-v1";

const EVALUATION_CRITERIA: JudgeCriterion[] = [
  {
    name: "教学目标",
    description:
      "目标是否清晰、可观察、可评价，并与课程标准/学科核心素养、教学活动、评价方式保持一致；只有口号式目标应给低分。"
  },
  {
    name: "学情分析",
    description:
      "是否基于学生已有经验、认知困难与个体差异，给出可操作的针对性支持；泛泛而谈“因材施教”应给低分。"
  },
  {
    name: "教学活动",
    description:
      "活动链条（导入、探究/练习、小结等）是否完整，任务、材料、时间与预期产出是否明确，活动是否服务于目标。"
  },
  {
    name: "课堂互动",
    description:
      "是否预设提问、追问、学生可能回答及教师反馈路径，能否回应不同质量的回答与课堂突发情况。"
  },
  {
    name: "反思改进",
    description:
      "是否基于具体证据（课堂事实、学生表现、资料引用）发现问题、分析原因，并形成下一轮可验证的改进行动。"
  },
  {
    name: "师德育人",
    description:
      "是否在教学内容与课堂行为中自然融入价值引导、教师关怀、公平提问与以身示范，而不是口号化贴标签。"
  }
];

const TRAINING_TYPE_FOCUS: Record<TrainingType, string> = {
  教案诊断: "本次评分对象为教案设计，重点核查目标—活动—评价一致性、学情依据与师德育人融入。",
  说课陪练: "本次评分对象为说课与答辩过程，重点核查说课结构完整性、理论依据、追问应答质量与反思改进。",
  模拟课堂: "本次评分对象为模拟课堂教学实录，重点核查教师提问/追问/反馈质量、课堂事件处理、学生参与与课堂关怀。",
  实习反思: "本次评分对象为实习反思文本，重点核查证据质量、问题与原因分析深度、理论连接与改进闭环。"
};

type EvaluationInput = {
  conversationId: string;
  trainingType: TrainingType;
  messages: StoredChatMessage[];
  citations: StoredCitation[];
};

export class TrainingEvaluationError extends Error {
  readonly code: "invalid_input" | "unavailable" | "invalid_output";

  constructor(
    message: string,
    code: "invalid_input" | "unavailable" | "invalid_output"
  ) {
    super(message);
    this.name = "TrainingEvaluationError";
    this.code = code;
  }
}

export async function createTrainingEvaluation({
  conversationId,
  trainingType,
  messages,
  citations
}: EvaluationInput): Promise<TrainingEvaluation> {
  // 第一道门：规则硬校验。确定性、零成本，不通过就不调用 LLM 评委。
  const precheck = precheckTrainingMaterial(messages);
  if (!precheck.ok) {
    throw new TrainingEvaluationError(precheck.reasons.join(" "), "invalid_input");
  }

  const transcript = buildTrainingTranscript(messages);
  const citationContext = buildCitationContext(citations);

  let judgeResponse;
  try {
    judgeResponse = await runLlmJudge({
      task: "training.evaluation",
      rubricVersion: TRAINING_EVALUATION_RUBRIC_VERSION,
      systemSuffix: buildEvaluationSystemSuffix(trainingType),
      criteria: EVALUATION_CRITERIA,
      materialLabel: `${trainingType}训练记录（教师/学员输入与平台产出）`,
      material: transcript,
      context: citationContext,
      extraRules: [
        `训练类型：${trainingType}。${TRAINING_TYPE_FOCUS[trainingType]}`,
        "评分只依据记录中出现的教学设计、对话、追问、课堂处理与反思证据；记录缺失的维度不得想象补全。",
        "diagnosis 用 1–3 条概括本轮最突出的优点或问题，每条必须指向具体证据。",
        "suggestions 给出 2–4 条可直接执行的下一步改进动作，避免“加强沟通”“提升素养”等空话。"
      ],
      maxTokens: 2048,
      timeoutMs: numberFromEnv("LLM_JUDGE_TIMEOUT_MS", 60000)
    });
  } catch (error) {
    if (error instanceof LlmJudgeError) {
      throw new TrainingEvaluationError(
        error.code === "invalid_output"
          ? "LLM 评委返回结构不合法，本次未生成评分，请重试。"
          : "LLM 评委暂不可用，请稍后重试。",
        error.code
      );
    }
    throw new TrainingEvaluationError("LLM 评委调用失败，请稍后重试。", "unavailable");
  }

  const { result, meta } = judgeResponse;

  return {
    id: `eval_${randomUUID()}`,
    conversationId,
    trainingType,
    overallScore: result.overallScore,
    dimensions: result.dimensions.map((dimension) => ({
      name: dimension.name,
      score: dimension.score,
      comment: dimension.comment,
      evidence: dimension.evidence
    })),
    diagnosis: result.diagnosis,
    suggestions: result.suggestions,
    nextTask: result.nextTask,
    citations: citations.slice(0, 3),
    createdAt: new Date().toISOString(),
    evaluator: {
      kind: "llm",
      provider: meta.provider,
      model: meta.model,
      rubricVersion: meta.rubricVersion,
      judgeAttempts: meta.judgeAttempts,
      usage: meta.usage,
      precheck: {
        messageCount: precheck.stats.messageCount,
        meaningfulCharacters: precheck.stats.meaningfulCharacters,
        uniqueCharacterRatio: Number(precheck.stats.uniqueCharacterRatio.toFixed(3))
      }
    }
  };
}

export function inferTrainingType(text: string): TrainingType {
  if (/说课|评委|说课稿/.test(text)) {
    return "说课陪练";
  }

  if (/模拟课堂|课堂提问|追问|学生回答/.test(text)) {
    return "模拟课堂";
  }

  if (/实习|反思|日志|课堂观察/.test(text)) {
    return "实习反思";
  }

  return "教案诊断";
}

function buildEvaluationSystemSuffix(trainingType: TrainingType) {
  return [
    `当前训练类型为「${trainingType}」。${TRAINING_TYPE_FOCUS[trainingType]}`,
    "评分粒度：85 分以上只用于证据充分、结构完整且体现学生中心与反思深度的优秀表现；典型合格表现落在 70–82；明显缺项或空话较多落在 50–69。",
    "不同维度之间应有区分度，不要给所有维度相同或接近的分数；必须指出记录中真实存在的具体证据或缺失。"
  ].join("\n");
}

function buildTrainingTranscript(messages: StoredChatMessage[]) {
  const maxLength = 9000;
  const labeled = messages
    .map((message, index) => {
      const speaker =
        message.role === "user"
          ? "教师/学员输入"
          : message.role === "assistant"
            ? "平台/助手产出"
            : message.role;
      return `【${speaker} · 第 ${index + 1} 条】\n${message.content.trim()}`;
    })
    .join("\n\n");

  if (labeled.length <= maxLength) {
    return labeled || "（本轮没有可评分的训练记录文本）";
  }

  return `（前文过长已截断，以下保留最近 ${maxLength} 字）\n${labeled.slice(-maxLength)}`;
}

function buildCitationContext(citations: StoredCitation[]) {
  if (citations.length === 0) {
    return "本轮训练未引用知识库资料。";
  }

  return citations
    .slice(0, 4)
    .map(
      (citation, index) =>
        `${index + 1}. 《${citation.documentName}》片段：${citation.snippet.slice(0, 320)}`
    )
    .join("\n");
}

function numberFromEnv(name: string, fallback: number) {
  const value = Number(process.env[name]);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}
