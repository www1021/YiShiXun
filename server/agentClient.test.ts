import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import {
  checkAgentServiceStatus,
  getAgentRuntimeMode,
  getAgentServiceUrl
} from "./agentClient.js";

async function withServer(
  handler: http.RequestListener,
  run: (baseUrl: string) => Promise<void>
) {
  const server = http.createServer(handler);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  const port = typeof address === "object" && address ? address.port : 0;
  try {
    await run(`http://127.0.0.1:${port}`);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

test("agent runtime mode defaults to python and switches with AGENT_RUNTIME", () => {
  const previous = process.env.AGENT_RUNTIME;
  try {
    delete process.env.AGENT_RUNTIME;
    assert.equal(getAgentRuntimeMode(), "python");
    process.env.AGENT_RUNTIME = " Python ";
    assert.equal(getAgentRuntimeMode(), "python");
    process.env.AGENT_RUNTIME = "node";
    assert.equal(getAgentRuntimeMode(), "node");
    process.env.AGENT_RUNTIME = "unknown";
    assert.equal(getAgentRuntimeMode(), "python");
  } finally {
    if (previous === undefined) {
      delete process.env.AGENT_RUNTIME;
    } else {
      process.env.AGENT_RUNTIME = previous;
    }
  }
});

test("agent service url falls back to the default and strips trailing slashes", () => {
  const previous = process.env.AGENT_SERVICE_URL;
  try {
    delete process.env.AGENT_SERVICE_URL;
    assert.equal(getAgentServiceUrl(), "http://127.0.0.1:8790");
    process.env.AGENT_SERVICE_URL = "http://127.0.0.1:9999///";
    assert.equal(getAgentServiceUrl(), "http://127.0.0.1:9999");
  } finally {
    if (previous === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previous;
    }
  }
});

test("status probe reports a reachable agent-service", async () => {
  const previous = process.env.AGENT_SERVICE_URL;
  try {
    await withServer(
      (_request, response) => {
        response.writeHead(200, { "content-type": "application/json" });
        response.end(JSON.stringify({ ok: true, service: "yishixun-agent", version: "0.1.0" }));
      },
      async (baseUrl) => {
        process.env.AGENT_SERVICE_URL = baseUrl;
        const status = await checkAgentServiceStatus(800);
        assert.equal(status.reachable, true);
        assert.equal(status.health?.service, "yishixun-agent");
        assert.ok(status.latencyMs >= 0);
      }
    );
  } finally {
    if (previous === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previous;
    }
  }
});

test("status probe reports unreachable when nothing listens", async () => {
  const previous = process.env.AGENT_SERVICE_URL;
  try {
    let closedPort = 0;
    await withServer(
      (_request, response) => {
        response.writeHead(200);
        response.end();
      },
      async (baseUrl) => {
        closedPort = Number(new URL(baseUrl).port);
      }
    );
    process.env.AGENT_SERVICE_URL = `http://127.0.0.1:${closedPort}`;
    const status = await checkAgentServiceStatus(400);
    assert.equal(status.reachable, false);
    assert.equal(status.health, null);
    assert.ok(status.error);
  } finally {
    if (previous === undefined) {
      delete process.env.AGENT_SERVICE_URL;
    } else {
      process.env.AGENT_SERVICE_URL = previous;
    }
  }
});
