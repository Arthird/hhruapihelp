import type { BackendResponse, NormalizedUpdate } from "./update.js";

export class BackendClient {
  constructor(
    private readonly baseUrl: string,
    private readonly token: string,
    private readonly timeoutMs: number,
    private readonly retryAttempts = 3,
    private readonly statusPollIntervalMs = 1000,
    private readonly statusPollTimeoutMs = 310_000,
    private readonly sleepFn: (delayMs: number) => Promise<void> = sleep,
    private readonly jitter: () => number = Math.random
  ) {}

  async submit(
    update: NormalizedUpdate,
    key: string,
    signal?: AbortSignal
  ): Promise<BackendResponse> {
    const result = await this.request<BackendResponse>("/internal/v1/updates", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": key
      },
      body: JSON.stringify(update),
      ...(signal ? { signal } : {})
    });
    if (!isPending(result)) return result;

    const deadline = Date.now() + this.statusPollTimeoutMs;
    while (Date.now() < deadline) {
      const retryAfterSeconds = result.retry_after_seconds ?? 1;
      await this.sleepFn(Math.max(retryAfterSeconds, this.statusPollIntervalMs / 1000) * 1000);
      const status = await this.status(key, signal);
      if (!isPending(status)) return status;
      if (status.retry_after_seconds !== undefined) {
        result.retry_after_seconds = status.retry_after_seconds;
      }
    }
    return result;
  }

  async status(key: string, signal?: AbortSignal): Promise<BackendResponse> {
    return this.request<BackendResponse>(
      `/internal/v1/updates/${encodeURIComponent(key)}/status`,
      { method: "GET", ...(signal ? { signal } : {}) }
    );
  }

  async delivered(key: string): Promise<void> {
    await this.request(`/internal/v1/updates/${encodeURIComponent(key)}/delivered`, {
      method: "POST"
    });
  }

  async clear(chatId: number, userId: number): Promise<void> {
    const query = new URLSearchParams({ chat_id: String(chatId), user_id: String(userId) });
    await this.request(`/internal/v1/actions/clear?${query.toString()}`, { method: "POST" });
  }

  async refreshKnowledge(actorMaxUserId: number): Promise<KnowledgeRefreshResponse> {
    const query = new URLSearchParams({ actor_max_user_id: String(actorMaxUserId) });
    return this.request<KnowledgeRefreshResponse>(
      `/internal/v1/knowledge/refresh?${query.toString()}`,
      { method: "POST" }
    );
  }

  async knowledgeStatus(actorMaxUserId: number): Promise<KnowledgeStatusResponse> {
    const query = new URLSearchParams({ actor_max_user_id: String(actorMaxUserId) });
    return this.request<KnowledgeStatusResponse>(
      `/internal/v1/knowledge/status?${query.toString()}`,
      { method: "GET" }
    );
  }

  async isAdmin(maxUserId: number): Promise<boolean> {
    const query = new URLSearchParams({ max_user_id: String(maxUserId) });
    const result = await this.request<{ is_admin: boolean }>(
      `/internal/v1/admins/status?${query.toString()}`,
      { method: "GET" }
    );
    return result.is_admin;
  }

  async admins(actorMaxUserId: number): Promise<AdminListResponse> {
    const query = new URLSearchParams({ actor_max_user_id: String(actorMaxUserId) });
    return this.request<AdminListResponse>(`/internal/v1/admins?${query.toString()}`, {
      method: "GET"
    });
  }

  async addAdmin(actorMaxUserId: number, maxUserId: number): Promise<void> {
    await this.request("/internal/v1/admins", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actor_max_user_id: actorMaxUserId, max_user_id: maxUserId })
    });
  }

  async removeAdmin(actorMaxUserId: number, maxUserId: number): Promise<void> {
    const query = new URLSearchParams({ actor_max_user_id: String(actorMaxUserId) });
    await this.request(`/internal/v1/admins/${maxUserId}?${query.toString()}`, {
      method: "DELETE"
    });
  }

  async ackAdminCommand(payload: {
    actor_max_user_id: number;
    update_type: string;
    update_timestamp: number;
    update_key: string;
  }): Promise<void> {
    await this.request("/internal/v1/admins/commands/ack", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
  }

  private async request<T = unknown>(path: string, init: RequestInit): Promise<T> {
    let lastError: unknown;
    for (let attempt = 0; attempt < this.retryAttempts; attempt += 1) {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), this.timeoutMs);
      try {
        const initSignal = init.signal;
        if (initSignal?.aborted) throw initSignal.reason ?? new DOMException("Aborted", "AbortError");
        const signal = initSignal && typeof AbortSignal.any === "function"
          ? AbortSignal.any([controller.signal, initSignal])
          : controller.signal;
        const response = await fetch(`${this.baseUrl}${path}`, {
          ...init,
          signal,
          headers: {
            Authorization: `Bearer ${this.token}`,
            ...(init.headers ?? {})
          }
        });
        if (isRetryableStatus(response.status)) {
          await discardBody(response);
          throw new RetryableBackendError(
            `Backend returned ${response.status}`,
            response.status,
            retryAfterMs(response.headers.get("Retry-After"))
          );
        }
        if (!response.ok) {
          const body = await response.text();
          throw new NonRetryableBackendError(
            `Backend returned ${response.status}: ${body.slice(0, 200)}`,
            response.status
          );
        }
        if (response.status === 204) return undefined as T;
        return (await response.json()) as T;
      } catch (error) {
        lastError = error;
        if (!isRetryableError(error)) throw error;
        if (attempt >= this.retryAttempts - 1) break;
        const delay = error instanceof RetryableBackendError && error.retryAfterMs !== null
          ? error.retryAfterMs
          : backoffWithJitter(attempt, this.jitter);
        await this.sleepFn(delay);
      } finally {
        clearTimeout(timeout);
      }
    }
    throw lastError;
  }
}

class RetryableBackendError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly retryAfterMs: number | null
  ) {
    super(message);
  }
}

class NonRetryableBackendError extends Error {
  constructor(
    message: string,
    readonly status: number
  ) {
    super(message);
  }
}

function isRetryableStatus(status: number): boolean {
  return status === 429 || status >= 500;
}

function isRetryableError(error: unknown): boolean {
  return (
    error instanceof RetryableBackendError ||
    (error instanceof Error && error.name === "AbortError") ||
    error instanceof TypeError
  );
}

function backoffWithJitter(attempt: number, jitter: () => number): number {
  const ceiling = Math.min(8000, 500 * 2 ** attempt);
  return Math.round(ceiling / 2 + jitter() * (ceiling / 2));
}

function retryAfterMs(value: string | null): number | null {
  if (!value) return null;
  const seconds = Number(value);
  if (Number.isFinite(seconds) && seconds >= 0) return seconds * 1000;
  const date = Date.parse(value);
  return Number.isNaN(date) ? null : Math.max(0, date - Date.now());
}

async function discardBody(response: Response): Promise<void> {
  try {
    await response.text();
  } catch {
    // The response is already failed; consuming the body is best-effort.
  }
}

function sleep(delayMs: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, delayMs));
}

function isPending(response: BackendResponse): boolean {
  return response.status === "queued" || response.status === "processing";
}

export type KnowledgeRefreshResponse = {
  started: boolean;
  already_running: boolean;
  job_id: number;
  status: string;
  stage: string;
};

export type KnowledgeStatusResponse = {
  job_id: number | null;
  trigger: string | null;
  status: string | null;
  stage: string | null;
  attempt: number | null;
  actor_max_user_id: number | null;
  yaml_sha256: string | null;
  markdown_sha256: string | null;
  previous_version_id: number | null;
  new_version_id: number | null;
  error_code: string | null;
  started_at: string | null;
  finished_at: string | null;
};

export type AdminListResponse = {
  admins: Array<{
    max_user_id: number;
    is_bootstrap: boolean;
    created_by_max_user_id: number | null;
  }>;
};

