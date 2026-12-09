import type { PublicOauthClient } from "@osdk/oauth";

type OSDK116RuntimeClient = PublicOauthClient & {
  rmTimeout?: () => void;
};

/** Isolates the internal timer hook exposed by @osdk/oauth 1.16.0. */
export class OSDK116RefreshLifecycle {
  cancelScheduledRefresh(client: PublicOauthClient): void {
    const runtimeClient = client as OSDK116RuntimeClient;
    if (typeof runtimeClient.rmTimeout !== "function") {
      throw new Error("@osdk/oauth 1.16.0 refresh timer control is unavailable");
    }
    runtimeClient.rmTimeout();
  }
}
