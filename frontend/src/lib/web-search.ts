// Web search (spec §10): whether the composer offers its "Web" switch
// (GET /chat/web-search), the person's last choice for it (kept in this
// browser), and the tenant's provider setting (GET/PUT /settings/web-search).
// The switch is the Copilot's chat alone: any other agent searches by its own
// setting (agent-web-search-panel.tsx), on every run.
import { useCallback, useSyncExternalStore } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";

export type WebSearchProvider = "searxng" | "brave" | "tavily" | "off";

export interface WebSearchSettingsDTO {
  /** The provider in effect; null when there is none at all. */
  provider: WebSearchProvider | null;
  /** The tenant's own SearXNG address; never the platform's. */
  baseUrl: string | null;
  /** Whether the tenant stored an API key. The key itself never comes back. */
  hasKey: boolean;
  source: "tenant" | "platform" | null;
  /** Whether the platform has a default to fall back to; nothing else about it. */
  platformAvailable: boolean;
}

export interface WebSearchSettingsUpdate {
  provider: WebSearchProvider | null;
  baseUrl?: string | null;
  /** Write-only. Left out, the stored key is kept. */
  apiKey?: string;
}

const SETTINGS_KEY = ["settings", "web-search"] as const;
const AVAILABLE_KEY = ["chat", "web-search"] as const;
export const WEB_CHOICE_STORAGE_KEY = "oc8-chat-web-search";

/** Whether this tenant (or the platform) has a search provider, with the
 *  question's own state: "no" is only known once it was answered. */
export function useWebSearchAvailability(enabled = true): {
  available: boolean;
  isLoading: boolean;
  isError: boolean;
} {
  const { data, isLoading, isError } = useQuery({
    queryKey: AVAILABLE_KEY,
    queryFn: () => api.get<{ available: boolean }>("/chat/web-search"),
    staleTime: 60_000,
    enabled,
  });
  return { available: data?.available === true, isLoading, isError };
}

/** Whether this tenant (or the platform) has a search provider. `enabled`
 *  false asks nothing and answers false. */
export function useWebSearchAvailable(enabled = true): boolean {
  return useWebSearchAvailability(enabled).available;
}

// Where storage is blocked the choice still holds for this visit.
let visitChoice: boolean | null = null;
const choiceListeners = new Set<() => void>();

/** The stored choice: on unless the person switched it off ("0"). */
function readStoredChoice(): boolean {
  try {
    return window.localStorage.getItem(WEB_CHOICE_STORAGE_KEY) !== "0";
  } catch {
    return visitChoice ?? true; // private window, blocked storage
  }
}

function subscribeChoice(onChange: () => void): () => void {
  choiceListeners.add(onChange);
  window.addEventListener("storage", onChange);
  return () => {
    choiceListeners.delete(onChange);
    window.removeEventListener("storage", onChange);
  };
}

/** The composer's "Web" switch: on by default, and the person's last choice in
 *  this browser after that. The server renders the default; on the client the
 *  stored choice is read from the first render on, and hydration corrects it
 *  before paint, so a stored "off" never flashes "on". */
export function useWebChoice(): [boolean, (on: boolean) => void] {
  const on = useSyncExternalStore(subscribeChoice, readStoredChoice, () => true);
  const set = useCallback((next: boolean) => {
    try {
      window.localStorage.setItem(WEB_CHOICE_STORAGE_KEY, next ? "1" : "0");
    } catch {
      visitChoice = next;
    }
    choiceListeners.forEach((fn) => fn());
  }, []);
  return [on, set];
}

export function useWebSearchSettings() {
  return useQuery({
    queryKey: SETTINGS_KEY,
    queryFn: () => api.get<WebSearchSettingsDTO>("/settings/web-search"),
  });
}

export function useUpdateWebSearchSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: WebSearchSettingsUpdate) =>
      api.put<WebSearchSettingsDTO>("/settings/web-search", body),
    onSuccess: (data) => {
      qc.setQueryData(SETTINGS_KEY, data);
      // The composer's switch follows the provider.
      void qc.invalidateQueries({ queryKey: AVAILABLE_KEY });
    },
  });
}
