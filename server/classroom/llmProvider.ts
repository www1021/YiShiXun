import { chatCompletion, hasConfiguredChatProvider } from "../ai/gateway.js";

export type LlmProvider = {
  generateStudentReaction(prompt: string, options?: { timeoutMs?: number }): Promise<string>;
  generateObserverTip(prompt: string): Promise<string>;
  generateClassroomReport(prompt: string, options?: { timeoutMs?: number }): Promise<string>;
  mode: "mock" | "llm";
};

export const mockLlmProvider: LlmProvider = {
  mode: "mock",
  async generateStudentReaction(prompt) {
    return `规则引擎学生反应：${prompt.slice(0, 80)}`;
  },
  async generateObserverTip(prompt) {
    return `规则引擎观察提示：${prompt.slice(0, 80)}`;
  },
  async generateClassroomReport(prompt) {
    return `规则引擎诊断报告：${prompt.slice(0, 80)}`;
  }
};

/**
 * 课堂链路的 LLM 超时。默认保留原有短超时（云端模型响应快）；
 * 本地 Ollama 等较慢模型可通过 CLASSROOM_LLM_TIMEOUT_MS 统一放大。
 */
export function classroomLlmTimeoutMs(fallbackMs: number): number {
  const configured = Number(process.env.CLASSROOM_LLM_TIMEOUT_MS || "");
  return Number.isFinite(configured) && configured > 0 ? configured : fallbackMs;
}

export function createClassroomLlmProvider(): LlmProvider {
  if (!hasConfiguredChatProvider()) {
    return mockLlmProvider;
  }

  return {
    mode: "llm",
    async generateStudentReaction(prompt, options) {
      return runClassroomModel(
        `你是虚拟课堂学生智能体。请严格按要求输出 JSON，不要输出 Markdown。\n${prompt}`,
        "classroom.student_reaction",
        options
      );
    },
    async generateObserverTip(prompt) {
      return runClassroomModel(
        `你是师范生微格教学课堂观察员。请只给一句具体、克制、可操作的实时建议。\n${prompt}`,
        "classroom.observer_tip"
      );
    },
    async generateClassroomReport(prompt, options) {
      return runClassroomModel(
        `你是师范生教学能力诊断专家。请用一段专业但简洁的话补充课堂诊断洞察。\n${prompt}`,
        "classroom.report_insight",
        options
      );
    }
  };
}

async function runClassroomModel(
  prompt: string,
  task: string,
  options: { timeoutMs?: number } = {}
) {
  const result = await chatCompletion({
    task,
    messages: [
      {
        role: "user",
        content: prompt
      }
    ],
    enableThinking: false,
    timeoutMs: options.timeoutMs ?? classroomLlmTimeoutMs(8000),
    maxTokens: 1024
  });

  return result.text.trim();
}
