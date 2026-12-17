import assert from "node:assert/strict";
import test from "node:test";
import {
  clearPromptCacheForTests,
  DEFAULT_JUDGE_SYSTEM_PROMPT,
  DEFAULT_ORCHESTRATOR_SYSTEM_PROMPT,
  getManagedPromptName,
  resolveSystemPrompt
} from "./prompts.js";

test("resolveSystemPrompt falls back to built-in prompts without Langfuse", async () => {
  const snapshot = {
    publicKey: process.env.LANGFUSE_PUBLIC_KEY,
    secretKey: process.env.LANGFUSE_SECRET_KEY,
    judgeName: process.env.LANGFUSE_PROMPT_JUDGE,
    orchestratorName: process.env.LANGFUSE_PROMPT_ORCHESTRATOR,
    mode: process.env.LANGFUSE_PROMPT_MANAGEMENT
  };
  delete process.env.LANGFUSE_PUBLIC_KEY;
  delete process.env.LANGFUSE_SECRET_KEY;
  delete process.env.LANGFUSE_PROMPT_JUDGE;
  delete process.env.LANGFUSE_PROMPT_ORCHESTRATOR;
  delete process.env.LANGFUSE_PROMPT_MANAGEMENT;
  clearPromptCacheForTests();

  try {
    assert.equal(getManagedPromptName("judge"), "yishixun-judge-system");
    assert.equal(getManagedPromptName("orchestrator"), "yishixun-orchestrator-system");
    assert.equal(await resolveSystemPrompt("judge"), DEFAULT_JUDGE_SYSTEM_PROMPT);
    assert.equal(
      await resolveSystemPrompt("orchestrator"),
      DEFAULT_ORCHESTRATOR_SYSTEM_PROMPT
    );

    process.env.LANGFUSE_PROMPT_JUDGE = "custom-judge-prompt";
    assert.equal(getManagedPromptName("judge"), "custom-judge-prompt");
    assert.equal(await resolveSystemPrompt("judge"), DEFAULT_JUDGE_SYSTEM_PROMPT);
  } finally {
    restore("LANGFUSE_PUBLIC_KEY", snapshot.publicKey);
    restore("LANGFUSE_SECRET_KEY", snapshot.secretKey);
    restore("LANGFUSE_PROMPT_JUDGE", snapshot.judgeName);
    restore("LANGFUSE_PROMPT_ORCHESTRATOR", snapshot.orchestratorName);
    restore("LANGFUSE_PROMPT_MANAGEMENT", snapshot.mode);
    clearPromptCacheForTests();
  }
});

function restore(name: string, value: string | undefined) {
  if (value === undefined) {
    delete process.env[name];
  } else {
    process.env[name] = value;
  }
}
