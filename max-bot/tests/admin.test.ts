import assert from "node:assert/strict";
import test from "node:test";

import { tryHandleAdminCommand } from "../src/handler.js";

const update = {
  update_type: "message_created",
  timestamp: 1,
  chat: { chat_id: 10, type: "dialog", title: null },
  user: { user_id: 20, first_name: "Admin", is_bot: false },
  message: {
    sender: { user_id: 20, first_name: "Admin", is_bot: false },
    recipient: { chat_id: 10, chat_type: "dialog" },
    timestamp: 1,
    body: { mid: "mid-1", text: "/sync" }
  }
};

test("tryHandleAdminCommand rejects non-admin commands", async () => {
  const sent: Array<{ chatId: number; text: string }> = [];
  const bot = {
    api: {
      sendMessageToChat: async (chatId: number, text: string) => {
        sent.push({ chatId, text });
      }
    }
  } as any;
  const backend = {
    isAdmin: async () => false,
    refreshKnowledge: async () => {
      throw new Error("must not be called");
    }
  } as any;

  assert.equal(await tryHandleAdminCommand(bot, update, backend), true);
  assert.deepEqual(sent, [{ chatId: 10, text: "Недостаточно прав." }]);
});

test("tryHandleAdminCommand starts sync for admin", async () => {
  const sent: string[] = [];
  const acked: string[] = [];
  const bot = {
    api: {
      sendMessageToChat: async (_chatId: number, text: string) => {
        sent.push(text);
      }
    }
  } as any;
  const backend = {
    isAdmin: async () => true,
    refreshKnowledge: async () => ({ job_id: 7, started: true }),
    ackAdminCommand: async (payload: { update_key: string }) => {
      acked.push(payload.update_key);
    }
  } as any;

  assert.equal(await tryHandleAdminCommand(bot, update, backend), true);
  assert.match(sent[0] ?? "", /запущено/);
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(acked, ["message_created:1:mid-1"]);
});

test("tryHandleAdminCommand accepts only known admin commands", async () => {
  const backend = {
    isAdmin: async () => true
  } as any;

  assert.equal(
    await tryHandleAdminCommand({} as any, { update_type: "bot_started" }, backend),
    false
  );
  assert.equal(
    await tryHandleAdminCommand(
      {} as any,
      {
        ...update,
        message: { ...update.message, body: { mid: "mid-2", text: "/help" } }
      },
      backend
    ),
    false
  );
});
