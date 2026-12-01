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
    if (request.url === "/internal/v1/admins?actor_max_user_id=123") {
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
