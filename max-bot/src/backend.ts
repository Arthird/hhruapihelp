import type { BackendResponse, NormalizedUpdate } from "./update.js";

export class BackendClient {
  constructor(
    private readonly baseUrl: string,
    private readonly token: string,
    private readonly timeoutMs: number
  ) {}

  async submit(update: NormalizedUpdate, key: string): Promise<BackendResponse> {
    return this.request<BackendResponse>("/internal/v1/updates", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": key
      },
      body: JSON.stringify(update)
    });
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
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), this.timeoutMs);
    try {
      let lastError: unknown;
      for (let attempt = 0; attempt < 3; attempt += 1) {
        try {
          const response = await fetch(`${this.baseUrl}${path}`, {
            ...init,
            signal: controller.signal,
            headers: {
              Authorization: `Bearer ${this.token}`,
              ...(init.headers ?? {})
            }
          });
          if (response.status >= 500 || response.status === 429) {
            throw new Error(`Backend returned ${response.status}`);
          }
          if (!response.ok) {
            const body = await response.text();
            throw new Error(`Backend returned ${response.status}: ${body.slice(0, 200)}`);
          }
          if (response.status === 204) return undefined as T;
          return (await response.json()) as T;
        } catch (error) {
          lastError = error;
          if (attempt < 2) {
            await new Promise((resolve) => setTimeout(resolve, 500 * 2 ** attempt));
          }
        }
      }
      throw lastError;
    } finally {
      clearTimeout(timeout);
    }
  }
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

