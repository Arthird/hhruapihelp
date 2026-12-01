import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

import type { Bot, Context } from "@maxhub/max-bot-api";

import { BackendClient } from "./backend.js";
import { extractCodeBlocks, splitMessage } from "./formatting.js";
import {
  isCallbackUpdate,
  normalizeUpdate,
  updateKey,
  type BackendReply,
  type NormalizedUpdate
} from "./update.js";

const SUPPORTED = new Set([
  "message_created",
  "message_callback",
  "bot_started",
  "bot_added",
  "bot_removed",
  "dialog_cleared",
  "dialog_removed",
  "bot_stopped"
]);

export type PendingReply = {
  update: NormalizedUpdate;
  reply: BackendReply;
  key: string;
};

export async function requestReply(
  update: any,
  backend: BackendClient
): Promise<PendingReply | null> {
  const type = String(update.update_type ?? "");
  if (!SUPPORTED.has(type)) return null;
  if (type === "message_created" && update.message?.sender?.is_bot) return null;

  let normalized: NormalizedUpdate;
  try {
    normalized = normalizeUpdate(update);
  } catch (error) {
    console.warn("update ignored", { error: String(error), type });
    return null;
  }
  const key = updateKey(update);
  const result = await backend.submit(normalized, key);
  if (!result.reply || result.already_delivered) return null;
  return { update: normalized, reply: result.reply, key };
}

export async function executeReply(
  bot: Bot<Context>,
  pending: PendingReply,
  backend: BackendClient
): Promise<void> {
  const extracted = extractCodeBlocks(pending.reply.text);
  const files = [...extracted.files, ...(pending.reply.attachments ?? [])];
  const parts = splitMessage(extracted.text);
  const callback = isCallbackUpdate(pending.update) ? pending.update.callback : null;
  if (callback) {
    await sendCallbackReply(bot, pending, extracted.text, files);
    await backend.delivered(pending.key);
    return;
  }
  const chatId = pending.update.chat.id;
  for (const part of parts) {
    await bot.api.sendMessageToChat(chatId, part, {
      format: pending.reply.format ?? "markdown"
    });
  }
  await sendFiles(bot, chatId, files);
  await backend.delivered(pending.key);
}

export async function tryHandleAdminCommand(
  bot: Bot<Context>,
  update: any,
  backend: BackendClient
): Promise<boolean> {
  if (update.update_type !== "message_created") return false;
  const text = String(update.message?.body?.text ?? "").trim();
  const command = text.split(/\s+/, 1)[0]?.toLowerCase();
  if (
    !["/sync", "/sync_status", "/admin_list", "/admin_add", "/admin_remove"].includes(command ?? "")
  ) {
    return false;
  }
  let normalized: NormalizedUpdate;
  try {
    normalized = normalizeUpdate(update);
  } catch (error) {
    console.warn("admin command ignored", { error: String(error) });
    return false;
  }
  const isAdmin = await backend.isAdmin(normalized.user.id);
  if (!isAdmin) {
    // Reject only this transport-side fast path. The normal backend flow still
    // claims the update after the database guard returns the standard refusal.
    await bot.api.sendMessageToChat(normalized.chat.id, "Недостаточно прав.", {
      format: "markdown"
    });
    return true;
  }
  const reply = await buildAdminReply(normalized, text, backend);
  await bot.api.sendMessageToChat(normalized.chat.id, reply, { format: "markdown" });
  void backend
    .ackAdminCommand({
      actor_max_user_id: normalized.user.id,
      update_type: normalized.update_type,
      update_timestamp: normalized.update_timestamp,
      update_key: updateKey(update)
    })
    .catch((error) => console.error("admin command ack failed", { error: String(error) }));
  return true;
}

async function buildAdminReply(
  update: NormalizedUpdate,
  text: string,
  backend: BackendClient
): Promise<string> {
  const [command = "", argument = ""] = text.split(/\s+/, 2);
  if (command === "/sync") {
    const result = await backend.refreshKnowledge(update.user.id);
    return result.started
      ? `Обновление знаний запущено. Job ID: ${result.job_id}. Проверить состояние: /sync_status.`
      : `Обновление уже выполняется. Job ID: ${result.job_id}. Проверить: /sync_status.`;
  }
  if (command === "/sync_status") {
    const status = await backend.knowledgeStatus(update.user.id);
    if (status.job_id === null) return "Обновлений знаний ещё не было.";
    return [
      `Статус: ${status.status ?? "unknown"}`,
      `Этап: ${status.stage ?? "unknown"}`,
      `Попытка: ${status.attempt ?? 0}`,
      `Запуск: ${status.trigger ?? "unknown"}`,
      status.new_version_id === null ? "" : `Версия знаний: ${status.new_version_id}`,
      status.error_code === null ? "" : `Ошибка: ${status.error_code}`
    ]
      .filter(Boolean)
      .join("\n");
  }
  if (command === "/admin_list") {
    const result = await backend.admins(update.user.id);
    return [
      "Администраторы:",
      ...result.admins.map(
        (admin) => `${admin.max_user_id}${admin.is_bootstrap ? " (bootstrap)" : ""}`
      )
    ].join("\n");
  }
  if (command === "/admin_add" || command === "/admin_remove") {
    const maxUserId = Number(argument);
    if (!Number.isSafeInteger(maxUserId) || maxUserId <= 0) {
      return `Использование: ${command} <max_user_id>`;
    }
    if (command === "/admin_add") {
      try {
        await backend.addAdmin(update.user.id, maxUserId);
        return `Администратор ${maxUserId} добавлен.`;
      } catch (error) {
        return error instanceof Error && error.message.includes("409")
          ? "Этот пользователь уже администратор."
          : "Не удалось добавить администратора.";
      }
    }
    try {
      await backend.removeAdmin(update.user.id, maxUserId);
      return `Администратор ${maxUserId} удалён.`;
    } catch (error) {
      return error instanceof Error && error.message.includes("409")
        ? "Нельзя удалить bootstrap- или последнего администратора."
        : "Не удалось удалить администратора.";
    }
  }
  return "Неизвестная административная команда.";
}

async function sendCallbackReply(
  bot: Bot<Context>,
  pending: PendingReply,
  text: string,
  files: Array<{ type: "file"; filename: string; mime_type: string; content: string }>
): Promise<void> {
  const callbackId = pending.update.callback?.callback_id;
  if (!callbackId) return;
  const parts = splitMessage(text);
  const first = parts.shift() ?? "";
  await bot.api.answerOnCallback(callbackId, {
    message: {
      text: first,
      format: pending.reply.format ?? "markdown"
    }
  });
  for (const part of parts) {
    await bot.api.sendMessageToChat(pending.update.chat.id, part, {
      format: pending.reply.format ?? "markdown"
    });
  }
  await sendFiles(bot, pending.update.chat.id, files);
}

async function sendFiles(
  bot: Bot<Context>,
  chatId: number,
  files: Array<{ type: "file"; filename: string; mime_type: string; content: string }>
): Promise<void> {
  if (files.length === 0) return;
  const directory = await mkdtemp(join(tmpdir(), "hh-bot-"));
  try {
    for (const file of files) {
      const path = join(directory, file.filename.replace(/[/\\]/g, "_"));
      await writeFile(path, file.content, "utf8");
      const attachment = await bot.api.uploadFile({ source: path });
      await bot.api.sendMessageToChat(chatId, "", { attachments: [attachment.toJson()] });
    }
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
}

export async function safeHandle(
  bot: Bot<Context>,
  update: any,
  backend: BackendClient
): Promise<void> {
  try {
    const pending = await requestReply(update, backend);
    if (pending) await executeReply(bot, pending, backend);
  } catch (error) {
    console.error("update handling failed", {
      type: update.update_type,
      error: error instanceof Error ? error.message : String(error)
    });
  }
}
