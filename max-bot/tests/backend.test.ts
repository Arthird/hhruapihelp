import assert from "node:assert/strict";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import test from "node:test";

import { BackendClient } from "../src/backend.js";

test("BackendClient sends auth and idempotency headers", async () => {
  let received: Record<string, string | string[] | undefined> = {};
  const server = createServer((request, response) => {
    received = request.headers;
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ reply: null, already_delivered: false }));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = (server.address() as AddressInfo).port;
  try {
    const client = new BackendClient(`http://127.0.0.1:${port}`, "token-1234567890123456", 2000);
    await client.submit(
      {
        update_type: "message_created",
        update_timestamp: 1,
        chat: { id: 1, type: "dialog", title: null },
        user: { id: 2, is_bot: false }
      },
      "message_created:1:mid-1"
    );
    assert.equal(received.authorization, "Bearer token-1234567890123456");
    assert.equal(received["idempotency-key"], "message_created:1:mid-1");
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("BackendClient exposes admin knowledge operations", async () => {
  const paths: string[] = [];
  const server = createServer((request, response) => {
    paths.push(request.url ?? "");
    response.writeHead(200, { "Content-Type": "application/json" });
    if (request.url?.startsWith("/internal/v1/admins/status")) {
      response.end(JSON.stringify({ is_admin: true }));
      return;
    }
    if (request.url?.startsWith("/internal/v1/admins?actor_max_user_id=123")) {
      response.end(
        JSON.stringify({ admins: [{ max_user_id: 123, is_bootstrap: true, created_by_max_user_id: null }] })
      );
      return;
    }
    if (request.url === "/internal/v1/admins/commands/ack") {
      response.end(JSON.stringify({ delivered: true }));
      return;
    }
    response.end(
      JSON.stringify({
        started: true,
        already_running: false,
        job_id: 7,
        status: "queued",
        stage: "queued",
        job_id_status: null
      })
    );
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = (server.address() as AddressInfo).port;
  try {
    const client = new BackendClient(`http://127.0.0.1:${port}`, "token-1234567890123456", 2000);
    await client.refreshKnowledge(123);
    await client.knowledgeStatus(123);
    assert.equal(await client.isAdmin(123), true);
    assert.equal((await client.admins(123)).admins[0]?.max_user_id, 123);
    await client.addAdmin(123, 456);
    await client.removeAdmin(123, 456);
    await client.ackAdminCommand({
      actor_max_user_id: 123,
      update_type: "message_created",
      update_timestamp: 1,
      update_key: "message_created:1:mid-1"
    });
    assert.deepEqual(paths, [
      "/internal/v1/knowledge/refresh?actor_max_user_id=123",
      "/internal/v1/knowledge/status?actor_max_user_id=123",
      "/internal/v1/admins/status?max_user_id=123",
      "/internal/v1/admins?actor_max_user_id=123",
      "/internal/v1/admins",
      "/internal/v1/admins/456?actor_max_user_id=123",
      "/internal/v1/admins/commands/ack"
    ]);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

function normalizedUpdate() {
  return {
    update_type: "message_created",
    update_timestamp: 1,
    chat: { id: 1, type: "dialog" as const, title: null },
    user: { id: 2, is_bot: false }
  };
}

test("BackendClient retries 503 with a fresh request", async () => {
  let calls = 0;
  const server = createServer((_request, response) => {
    calls += 1;
    if (calls === 1) {
      response.writeHead(503);
      response.end("unavailable");
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ reply: null, already_delivered: false, status: "ignored" }));
  });
  await listen(server);
  try {
    const client = makeClient(server, { retryAttempts: 2, sleep: async () => {} });
    await client.submit(normalizedUpdate(), "message_created:1:mid-1");
    assert.equal(calls, 2);
  } finally {
    await close(server);
  }
});

test("BackendClient applies exponential backoff with jitter", async () => {
  const delays: number[] = [];
  let calls = 0;
  const server = createServer((_request, response) => {
    calls += 1;
    response.writeHead(503);
    response.end("unavailable");
  });
  await listen(server);
  try {
    const client = makeClient(server, {
      retryAttempts: 3,
      sleep: async (delay) => {
        delays.push(delay);
      }
    });
    await assert.rejects(
      () => client.submit(normalizedUpdate(), "message_created:1:mid-backoff"),
      /503/
    );
    assert.equal(calls, 3);
    assert.equal(delays.length, 2);
    assert.ok(delays[0] !== undefined && delays[0] >= 250 && delays[0] <= 500);
    assert.ok(delays[1] !== undefined && delays[1] >= 500 && delays[1] <= 1000);
  } finally {
    await close(server);
  }
});

test("BackendClient retries timeout with a fresh attempt", async () => {
  let calls = 0;
  const server = createServer((_request, response) => {
    calls += 1;
    if (calls === 1) {
      setTimeout(() => {
        response.writeHead(200, { "Content-Type": "application/json" });
        response.end(JSON.stringify({ reply: null, already_delivered: false }));
      }, 100);
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ reply: null, already_delivered: false, status: "ignored" }));
  });
  await listen(server);
  try {
    const client = new BackendClient(
      baseUrl(server),
      "token-1234567890123456",
      20,
      2,
      1,
      1000,
      async () => {},
      () => 0.5
    );
    await client.submit(normalizedUpdate(), "message_created:1:mid-timeout");
    assert.equal(calls, 2);
  } finally {
    await close(server);
  }
});

test("BackendClient does not retry authorization errors", async () => {
  let calls = 0;
  const server = createServer((_request, response) => {
    calls += 1;
    response.writeHead(401);
    response.end("unauthorized");
  });
  await listen(server);
  try {
    const client = makeClient(server, { retryAttempts: 3 });
    await assert.rejects(
      () => client.submit(normalizedUpdate(), "message_created:1:mid-auth"),
      /401/
    );
    assert.equal(calls, 1);
  } finally {
    await close(server);
  }
});

test("BackendClient does not retry validation errors", async () => {
  let calls = 0;
  const server = createServer((_request, response) => {
    calls += 1;
    response.writeHead(400);
    response.end("bad request");
  });
  await listen(server);
  try {
    const client = makeClient(server, { retryAttempts: 3 });
    await assert.rejects(
      () => client.submit(normalizedUpdate(), "message_created:1:mid-bad-request"),
      /400/
    );
    assert.equal(calls, 1);
  } finally {
    await close(server);
  }
});

test("BackendClient polls an in-progress update until the result is ready", async () => {
  const paths: string[] = [];
  const server = createServer((request, response) => {
    paths.push(request.url ?? "");
    response.writeHead(200, { "Content-Type": "application/json" });
    if (request.url === "/internal/v1/updates") {
      response.end(
        JSON.stringify({
          reply: null,
          already_delivered: false,
          status: "processing",
          retry_after_seconds: 0.01
        })
      );
      return;
    }
    response.end(
      JSON.stringify({
        reply: { text: "Готовый ответ", format: "markdown", attachments: [] },
        already_delivered: false,
        status: "replied"
      })
    );
  });
  await listen(server);
  try {
    const client = makeClient(server, { retryAttempts: 1, sleep: async () => {} });
    const response = await client.submit(normalizedUpdate(), "message_created:1:mid-wait");
    assert.equal(response.reply?.text, "Готовый ответ");
    assert.deepEqual(paths, [
      "/internal/v1/updates",
      "/internal/v1/updates/message_created%3A1%3Amid-wait/status"
    ]);
  } finally {
    await close(server);
  }
});

test("BackendClient aborts an in-progress status wait on shutdown", async () => {
  const server = createServer((request, response) => {
    if (request.url === "/internal/v1/updates") {
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(
        JSON.stringify({
          reply: null,
          already_delivered: false,
          status: "processing",
          retry_after_seconds: 1
        })
      );
      return;
    }
    // Leave the status request open; the client must abort it on shutdown.
  });
  await listen(server);
  try {
    const client = makeClient(server, { retryAttempts: 1 });
    const controller = new AbortController();
    const pending = client.submit(
      normalizedUpdate(),
      "message_created:1:mid-shutdown",
      controller.signal
    );
    setTimeout(() => controller.abort(), 20);
    await assert.rejects(pending, /aborted|AbortError/i);
  } finally {
    await close(server);
  }
});

function makeClient(
  server: ReturnType<typeof createServer>,
  options: { retryAttempts: number; sleep?: (delayMs: number) => Promise<void> }
): BackendClient {
  return new BackendClient(
    baseUrl(server),
    "token-1234567890123456",
    2000,
    options.retryAttempts,
    1000,
    310_000,
    options.sleep ?? (async () => {}),
    () => 0.5
  );
}

function baseUrl(server: ReturnType<typeof createServer>): string {
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
}

async function listen(server: ReturnType<typeof createServer>): Promise<void> {
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
}

async function close(server: ReturnType<typeof createServer>): Promise<void> {
  await new Promise<void>((resolve) => server.close(() => resolve()));
}
