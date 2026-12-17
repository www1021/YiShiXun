/**
 * 规则前置硬校验（hard precheck）。
 *
 * 职责边界：
 * - 这里只做「确定性」判断（有没有内容、够不够长、是不是重复灌水、有没有用户输入），
 *   对错唯一，零成本、零延迟，不调用任何模型。
 * - 不通过就直接拒绝，避免把无效材料送给 LLM 评委浪费 token；
 * - 通过后，语义质量（目标是否合理、学情是否贴合……）交给 LLM 评委打分。
 */

export type PrecheckMessage = {
  role: string;
  content: string;
};

export type PrecheckStats = {
  messageCount: number;
  userMessageCount: number;
  meaningfulCharacters: number;
  userMeaningfulCharacters: number;
  uniqueCharacterRatio: number;
};

export type PrecheckResult =
  | { ok: true; stats: PrecheckStats }
  | { ok: false; code: "invalid_input"; reasons: string[]; stats: PrecheckStats };

/** 训练记录至少需要多少个有效字符（去掉空白、标点、符号后统计） */
export const PRECHECK_MIN_MEANINGFUL_CHARACTERS = 30;
/** 有效字符里去重占比低于该值视为重复灌水（如「啊啊啊啊…」） */
export const PRECHECK_MIN_UNIQUE_CHARACTER_RATIO = 0.12;

const MEANINGFUL_CHAR_PATTERN = /[\p{L}\p{N}]/u;

function countMeaningful(content: string): { total: number; unique: number } {
  let total = 0;
  const unique = new Set<string>();
  for (const char of content) {
    if (MEANINGFUL_CHAR_PATTERN.test(char)) {
      total += 1;
      unique.add(char);
    }
  }
  return { total, unique: unique.size };
}

export function precheckTrainingMaterial(
  messages: PrecheckMessage[],
  options: { minMeaningfulCharacters?: number; minUniqueCharacterRatio?: number } = {}
): PrecheckResult {
  const minMeaningful =
    options.minMeaningfulCharacters ?? PRECHECK_MIN_MEANINGFUL_CHARACTERS;
  const minUniqueRatio =
    options.minUniqueCharacterRatio ?? PRECHECK_MIN_UNIQUE_CHARACTER_RATIO;

  let meaningfulCharacters = 0;
  let userMeaningfulCharacters = 0;
  let userMessageCount = 0;
  const uniqueCharacters = new Set<string>();

  for (const message of messages) {
    const content = typeof message.content === "string" ? message.content : "";
    const { total, unique } = countMeaningful(content);
    meaningfulCharacters += total;
    if (message.role === "user") {
      userMessageCount += 1;
      userMeaningfulCharacters += total;
    }
    for (const char of content) {
      if (MEANINGFUL_CHAR_PATTERN.test(char)) {
        uniqueCharacters.add(char);
      }
    }
  }

  const stats: PrecheckStats = {
    messageCount: messages.length,
    userMessageCount,
    meaningfulCharacters,
    userMeaningfulCharacters,
    uniqueCharacterRatio:
      meaningfulCharacters === 0
        ? 0
        : uniqueCharacters.size / meaningfulCharacters
  };

  const reasons: string[] = [];

  if (meaningfulCharacters === 0) {
    reasons.push("训练记录为空，缺少可用于评分的文本内容。");
  } else if (meaningfulCharacters < minMeaningful) {
    reasons.push(
      `训练记录内容过短（有效字符 ${meaningfulCharacters} 个，至少需要 ${minMeaningful} 个），无法进行质量评分。`
    );
  } else if (stats.uniqueCharacterRatio < minUniqueRatio) {
    reasons.push("训练记录重复度过高，缺少有效信息，无法进行质量评分。");
  }

  if (userMeaningfulCharacters === 0) {
    reasons.push("训练记录中缺少教师/学员的输入内容，无法评分。");
  }

  if (reasons.length > 0) {
    return { ok: false, code: "invalid_input", reasons, stats };
  }

  return { ok: true, stats };
}
