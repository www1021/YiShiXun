import test from "node:test";
import assert from "node:assert/strict";
import { pythonTraceToAgentSteps } from "./pythonRunTrace.js";

test("pythonTraceToAgentSteps maps python node trace into AgentTraceStep", () => {
  const steps = pythonTraceToAgentSteps(
    [
      { node: "retrieve", ok: true, latencyMs: 12.4, detail: "hits=2" },
      { node: "orchestrate", ok: false, latencyMs: 100, detail: "responders=1" },
      { node: "student_actor", latencyMs: Number.NaN }
    ],
    { provider: "ollama", model: "qwen2.5:7b" }
  );

  assert.equal(steps.length, 3);
  assert.deepEqual(steps[0], {
    index: 0,
    type: "tool",
    ok: true,
    latencyMs: 12.4,
    provider: "ollama",
    model: "qwen2.5:7b",
    toolName: "rag_search",
    resultPreview: "retrieve: hits=2"
  });
  assert.equal(steps[1].type, "llm");
  assert.equal(steps[1].ok, false);
  assert.equal(steps[1].toolName, undefined);
  assert.equal(steps[1].resultPreview, "orchestrate: responders=1");
  assert.equal(steps[2].ok, true);
  assert.equal(steps[2].latencyMs, 0);
  assert.equal(steps[2].resultPreview, "student_actor");
  assert.equal(steps[2].toolName, undefined);
  assert.deepEqual(pythonTraceToAgentSteps(undefined), []);
});
