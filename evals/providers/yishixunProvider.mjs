import { execFile } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

/**
 * promptfoo 自定义 JS provider：把评测用例交给 evals/runEvalCase.ts（tsx）执行，
 * 直接走生产代码（规则预检 → 模型网关 → LLM 评委 / 工具调用循环）。
 *
 * config.mode: "judge"（默认）或 "orchestrator"
 * context.vars: 评测用例变量（trainingType/material 或 subject/grade/topic/teacherText）
 */

const here = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(here, "../..");
const tsxBin = path.join(rootDir, "node_modules", ".bin", "tsx");
const scriptPath = path.join(rootDir, "evals", "runEvalCase.ts");

export default class YishixunEvalProvider {
  constructor(options = {}) {
    this.providerId = options.id || "yishixun-eval";
    this.config = options.config || {};
  }

  id() {
    return this.providerId;
  }

  async callApi(_prompt, context = {}) {
    const vars = context.vars || {};
    const payload = {
      mode: this.config.mode || vars.mode || "judge",
      ...vars
    };
    const startedAt = Date.now();

    return await new Promise((resolve) => {
      const child = execFile(
        tsxBin,
        [scriptPath],
        {
          cwd: rootDir,
          env: {
            ...process.env,
            PROMPTFOO_EVAL_RUN: "1"
          },
          timeout: Number(process.env.EVAL_TIMEOUT_MS || 180000),
          maxBuffer: 8 * 1024 * 1024
        },
        (error, stdout, stderr) => {
          const latencyMs = Date.now() - startedAt;
          if (error) {
            resolve({
              output: JSON.stringify({
                ok: false,
                code: "exec_error",
                message: (stderr || error.message || "eval script failed").trim()
              }),
              error: error.message,
              latencyMs
            });
            return;
          }

          const text = String(stdout || "").trim();
          try {
            const data = JSON.parse(text);
            const usage = data?.evaluator?.usage;
            resolve({
              output: JSON.stringify(data),
              latencyMs,
              ...(usage
                ? {
                    tokenUsage: {
                      total: usage.totalTokens || 0,
                      prompt: usage.promptTokens || 0,
                      completion: usage.completionTokens || 0
                    }
                  }
                : {})
            });
          } catch {
            resolve({ output: text, latencyMs });
          }
        }
      );

      child.stdin?.end(JSON.stringify(payload));
    });
  }
}
