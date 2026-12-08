// Web search (spec §10): whether the composer offers its "Web" switch
// (GET /chat/web-search), the person's last choice for it (kept in this
// browser), and the tenant's provider setting (GET/PUT /settings/web-search).
// The switch is the Copilot's chat alone: any other agent searches by its own
// setting (agent-web-search-panel.tsx), on every run.
import { useCallback, useEffect, useState } from "react";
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

/** The stored choice: on unless the person switched it off ("0"). */
function readStoredChoice(): boolean {
  try {
    return window.localStorage.getItem(WEB_CHOICE_STORAGE_KEY) !== "0";
  } catch {
    return true; // private window, blocked storage: on, as by default
  }
}

/** The composer's "Web" switch: on by default, and the person's last choice in
 *  this browser after that. The server and the first client render both show
 *  the default; the stored choice is applied right after mount, so hydration
 *  never differs. */
export function useWebChoice(): [boolean, (on: boolean) => void] {
  const [on, setOn] = useState(true);
  useEffect(() => {
    setOn(readStoredChoice());
  }, []);
  const set = useCallback((next: boolean) => {
    setOn(next);
    try {
      window.localStorage.setItem(WEB_CHOICE_STORAGE_KEY, next ? "1" : "0");
    } catch {
      /* the choice still holds for this visit */
    }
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
