#!/usr/bin/env node
/**
 * 多智能体触发判定的可复现评测（确定性、零 token）：
 * 用人工标注的 golden 集量出真实误触发率（负例被判触发的比例 FPR），
 * 与运行期的「空产出率」代理指标严格区分——后者只能提示白跑，不能证明误触发。
 * 需要 tsx 以复用 server/a2a/a2aClient.ts 的 explainTeamTrigger。
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "../..");
const goldenPath = path.join(
  repoRoot,
  "docs/experiments/data/team-trigger-golden.json"
);
const outputPath = path.join(
  repoRoot,
  "docs/experiments/data/team-trigger-eval.json"
);

// 用 tsx 子进程执行 TS 判定函数，避免重复实现规则导致评测失真。
const { execFileSync } = await import("node:child_process");
const tsxBin = path.join(repoRoot, "node_modules", ".bin", "tsx");
const probe = `
import { readFileSync } from "node:fs";
import { explainTeamTrigger } from ${JSON.stringify(path.join(repoRoot, "server/a2a/a2aClient.ts"))};
const lines = JSON.parse(readFileSync(0, "utf-8"));
const out = lines.map((text) => explainTeamTrigger(text));
process.stdout.write(JSON.stringify(out));
`;
const golden = JSON.parse(fs.readFileSync(goldenPath, "utf-8"));
const texts = golden.cases.map((item) => item.text);
const decisions = JSON.parse(
  execFileSync(tsxBin, ["-e", probe], {
    input: JSON.stringify(texts),
    encoding: "utf-8",
    cwd: repoRoot,
    maxBuffer: 8 * 1024 * 1024
  })
);

const confusion = { tp: 0, fp: 0, tn: 0, fn: 0 };
const rows = golden.cases.map((item, index) => {
  const expected = item.expected === true;
  const predicted = decisions[index].triggered === true;
  const outcome = expected
    ? predicted ? "tp" : "fn"
    : predicted ? "fp" : "tn";
  confusion[outcome] += 1;
  return {
    id: item.id,
    category: item.category,
    note: item.note,
    text: item.text,
    expected,
    predicted,
    rule: decisions[index].rule,
    outcome
  };
});

const rate = (part, whole) =>
  whole === 0 ? 0 : Math.round((part / whole) * 1000) / 1000;
const summary = {
  total: rows.length,
  positives: confusion.tp + confusion.fn,
  negatives: confusion.tn + confusion.fp,
  confusion,
  // 误触发率 FPR：不该触发却触发的比例——这是「误触发率」的严格定义。
  falsePositiveRate: rate(confusion.fp, confusion.tn + confusion.fp),
  // 漏触发率 FNR：该触发却没触发的比例。
  falseNegativeRate: rate(confusion.fn, confusion.tp + confusion.fn),
  precision: rate(confusion.tp, confusion.tp + confusion.fp),
  recall: rate(confusion.tp, confusion.tp + confusion.fn),
  accuracy: rate(confusion.tp + confusion.tn, rows.length)
};

const output = {
  updatedAt: new Date().toISOString(),
  goldenDescription: golden.description,
  summary,
  falsePositives: rows.filter((row) => row.outcome === "fp"),
  falseNegatives: rows.filter((row) => row.outcome === "fn"),
  rows
};
fs.mkdirSync(path.dirname(outputPath), { recursive: true });
fs.writeFileSync(outputPath, `${JSON.stringify(output, null, 2)}\n`, "utf-8");

console.log(
  `判定评测 ${summary.total} 条：TP=${confusion.tp} FP=${confusion.fp} ` +
    `TN=${confusion.tn} FN=${confusion.fn}`
);
console.log(
  `误触发率(FPR)=${summary.falsePositiveRate} · 漏触发率(FNR)=${summary.falseNegativeRate} · ` +
    `precision=${summary.precision} · recall=${summary.recall} · accuracy=${summary.accuracy}`
);
if (summary.falsePositives) {
  for (const row of output.falsePositives) {
    console.log(`  [误触发] ${row.id} ${row.rule}: ${row.text}`);
  }
}
for (const row of output.falseNegatives) {
  console.log(`  [漏触发] ${row.id} ${row.rule}: ${row.text}`);
}
console.log(`written: ${path.relative(repoRoot, outputPath)}`);
