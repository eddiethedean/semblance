import type { PublicOauthClient } from "@osdk/oauth";

const tokenPath = "/multipass/api/oauth2/token";

interface PendingRefresh {
  settled: Promise<void>;
  finish: () => void;
}

type OSDK116RuntimeClient = PublicOauthClient & {
  rmTimeout?: () => void;
};

/** Coordinates sign-out with the timer and refresh lifecycle in @osdk/oauth 1.16.0. */
export class OSDK116RefreshLifecycle {
  private client?: PublicOauthClient;
  private readonly pending = new Set<PendingRefresh>();

  readonly fetch: typeof window.fetch = async (input, init) => {
    if (!isRefreshRequest(input, init)) {
      return window.fetch(input, init);
    }

    let resolve!: () => void;
    let completed = false;
    const pending: PendingRefresh = {
      settled: new Promise<void>((done) => {
        resolve = done;
      }),
      finish: () => {
        if (completed) return;
        completed = true;
        this.pending.delete(pending);
        resolve();
      },
    };
    this.pending.add(pending);

    try {
      const response = await window.fetch(input, init);
      if (!response.ok) pending.finish();
      return response;
    } catch (error) {
      pending.finish();
      throw error;
    }
  };

  attach(client: PublicOauthClient): void {
    this.client = client;
    client.addEventListener("refresh", () => {
      for (const pending of this.pending) pending.finish();
    });
  }

  cancelScheduledRefresh(): void {
    const client = this.client as OSDK116RuntimeClient | undefined;
    if (typeof client?.rmTimeout !== "function") {
      throw new Error("@osdk/oauth 1.16.0 refresh timer control is unavailable");
    }
    client.rmTimeout();
  }

  async waitForRefreshes(): Promise<void> {
    while (this.pending.size > 0) {
      await Promise.all([...this.pending].map((pending) => pending.settled));
    }
    await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
  }
}

function isRefreshRequest(input: RequestInfo | URL, init?: RequestInit): boolean {
  const requestUrl =
    input instanceof Request
      ? input.url
      : input instanceof URL
        ? input.href
        : input;
  let url: URL;
  try {
    url = new URL(requestUrl, window.location.href);
  } catch {
    return false;
  }
  if (url.pathname !== tokenPath) return false;

  const body = init?.body;
  const parameters =
    body instanceof URLSearchParams
      ? body
      : typeof body === "string"
        ? new URLSearchParams(body)
        : undefined;
  return parameters?.get("grant_type") === "refresh_token";
}
