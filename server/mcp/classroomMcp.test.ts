import assert from "node:assert/strict";
import test from "node:test";
import { Client } from "@modelcontextprotocol/client";
import { InMemoryTransport } from "@modelcontextprotocol/server";
import { ClassroomService } from "../classroom/classroomService.js";
import { createClassroomMcpServer } from "./classroomMcp.js";

function textOf(result: { content?: unknown }): string {
  const blocks = Array.isArray(result.content) ? result.content : [];
  return blocks
    .map((block) =>
      block && typeof block === "object" && "text" in block
        ? String((block as { text?: unknown }).text || "")
        : ""
    )
    .join("\n");
}

test("classroom MCP server exposes classroom tools and reuses live service state", async () => {
  const service = new ClassroomService();
  const { sessionId } = service.createClassroom({
    subject: "数学",
    grade: "五年级",
    topic: "分数的意义",
    classType: "普通班",
    trainingGoal: "提问训练",
    difficulty: "普通"
  });

  const server = createClassroomMcpServer({
    classroomService: service,
    searchKnowledge: async ({ query, topK }) => [
      {
        id: "cite-1",
        documentName: "义务教育数学课程标准.pdf",
        knowledgeBaseName: "课标库",
        snippet: `${query} 相关片段（topK=${topK}）`,
        score: 0.92
      }
    ],
    listAgentRuns: () => [],
    getLlmUsageSummary: () => ({
      totals: {
        calls: 0,
        succeeded: 0,
        failed: 0,
        promptTokens: 0,
        completionTokens: 0,
        totalTokens: 0,
        estimatedCalls: 0,
        fallbackCalls: 0
      },
      byProvider: [],
      byTask: [],
      latencyMs: { p50: 0, p95: 0, max: 0 },
      recentErrors: []
    })
  });

  const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
  await server.connect(serverTransport);
  const client = new Client({ name: "yishixun-mcp-test", version: "1.0.0" });
  await client.connect(clientTransport);

  try {
    const tools = await client.listTools();
    const names = tools.tools.map((tool) => tool.name);
    for (const expected of [
      "list_classroom_sessions",
      "get_classroom_state",
      "get_classroom_timeline",
      "control_classroom",
      "search_knowledge",
      "list_agent_runs",
      "get_ai_usage"
    ]) {
      assert.ok(names.includes(expected), `missing tool ${expected}`);
    }

    const sessions = JSON.parse(
      textOf(await client.callTool({ name: "list_classroom_sessions", arguments: {} }))
    );
    assert.equal(sessions.sessions.length, 1);
    assert.equal(sessions.sessions[0].sessionId, sessionId);
    assert.equal(sessions.sessions[0].status, "running");

    const state = JSON.parse(
      textOf(
        await client.callTool({
          name: "get_classroom_state",
          arguments: { sessionId }
        })
      )
    );
    assert.equal(state.topic, "分数的意义");
    assert.equal(state.students.length, 5);
    assert.ok(state.students[0].behaviorBlueprint?.goal);
    assert.equal(state.control.mode, "running");

    const controlResult = await client.callTool({
      name: "control_classroom",
      arguments: {
        sessionId,
        action: "steer",
        instruction: "让沉默型学生更愿意举手"
      }
    });
    const control = JSON.parse(textOf(controlResult));
    assert.equal(control.control.directives.length, 1);
    assert.equal(control.control.directives[0].instruction, "让沉默型学生更愿意举手");
    assert.equal(
      service.getClassroom(sessionId)?.control?.directives[0]?.instruction,
      "让沉默型学生更愿意举手"
    );

    const timeline = JSON.parse(
      textOf(
        await client.callTool({
          name: "get_classroom_timeline",
          arguments: { sessionId, limit: 2 }
        })
      )
    );
    assert.equal(timeline.items.length, 2);

    const search = JSON.parse(
      textOf(
        await client.callTool({
          name: "search_knowledge",
          arguments: { query: "分数的意义", topK: 3 }
        })
      )
    );
    assert.equal(search.citations[0].documentName, "义务教育数学课程标准.pdf");
    assert.match(search.citations[0].snippet, /topK=3/);

    const missing = await client.callTool({
      name: "get_classroom_state",
      arguments: { sessionId: "not-exist" }
    });
    assert.equal(missing.isError, true);
    assert.match(textOf(missing), /not_found/);
  } finally {
    await client.close();
    await server.close();
  }
});
