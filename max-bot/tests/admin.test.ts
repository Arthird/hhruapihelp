import assert from "node:assert/strict";
import test from "node:test";

import { safeHandle, tryHandleAdminCommand } from "../src/handler.js";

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

test("tryHandleAdminCommand routes non-admin commands through the idempotent backend flow", async () => {
  const sent: Array<{ chatId: number; text: string }> = [];
  const bot = {
    api: {
      sendMessageToChat: async (chatId: number, text: string) => {
        sent.push({ chatId, text });
      }
    }
  } as any;
  const backend = {
    submit: async () => ({
      reply: { text: "Недостаточно прав." },
      already_delivered: false
    }),
    delivered: async () => undefined
  } as any;

  assert.equal(await tryHandleAdminCommand(bot, update, backend), true);
  assert.deepEqual(sent, [{ chatId: 10, text: "Недостаточно прав." }]);
});

test("tryHandleAdminCommand sends the backend sync reply before acknowledging it", async () => {
  const sent: string[] = [];
  const calls: string[] = [];
  const bot = {
    api: {
      sendMessageToChat: async (_chatId: number, text: string) => {
        sent.push(text);
      }
    }
  } as any;
  const backend = {
    submit: async (_update: unknown, key: string) => {
      calls.push(`submit:${key}`);
      return {
        reply: {
          text: "Обновление знаний запущено. Job ID: 7. Проверить состояние: /sync_status."
        },
        already_delivered: false
      };
    },
    delivered: async (key: string) => {
      calls.push(`delivered:${key}`);
    }
  } as any;

  assert.equal(await tryHandleAdminCommand(bot, update, backend), true);
  assert.match(sent[0] ?? "", /запущено/);
  assert.deepEqual(calls, [
    "submit:message_created:1:mid-1",
    "delivered:message_created:1:mid-1"
  ]);
});

test("tryHandleAdminCommand skips the action when the backend reports a redelivery", async () => {
  const sent: string[] = [];
  let submits = 0;
  const bot = {
    api: {
      sendMessageToChat: async (_chatId: number, text: string) => {
        sent.push(text);
      }
    }
  } as any;
  const backend = {
    submit: async () => {
      submits += 1;
      return { reply: null, already_delivered: true };
    }
  } as any;

  assert.equal(await tryHandleAdminCommand(bot, update, backend), true);
  assert.equal(submits, 1);
  assert.deepEqual(sent, []);
});

test("safeHandle reports backend failures without leaking details", async () => {
  const sent: string[] = [];
  const bot = {
    api: {
      sendMessageToChat: async (_chatId: number, text: string) => {
        sent.push(text);
      }
    }
  } as any;
  const backend = {
    submit: async () => {
      throw new Error("secret backend detail");
    }
  } as any;

  await safeHandle(bot, update, backend);

  assert.deepEqual(sent, ["Сервис временно недоступен. Попробуйте позже."]);
});

test("tryHandleAdminCommand accepts only known admin commands", async () => {
  let submissions = 0;
  const backend = {
    submit: async () => {
      submissions += 1;
      return { reply: null, already_delivered: false };
    }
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
  for (const command of ["/unknown_admin_command", "/legacy_command 20"]) {
    assert.equal(
      await tryHandleAdminCommand(
        {} as any,
        {
          ...update,
          message: { ...update.message, body: { mid: `mid-${command}`, text: command } }
        },
        backend
      ),
      false
    );
  }
  assert.equal(submissions, 0);
});
