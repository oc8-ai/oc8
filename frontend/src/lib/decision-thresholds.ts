// The confidence each decision purpose needs (GET/PUT
// /settings/decision-thresholds, `oc8.decide`). PUT replaces the whole
// setting: a purpose sent as null, or left out, goes back to its default.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";

export interface DecisionThresholdDTO {
  purpose: string;
  /** What decisions use now: the override, else the default. */
  value: number;
  default: number;
  overridden: boolean;
}

export interface DecisionThresholdsDTO {
  thresholds: DecisionThresholdDTO[];
  min: number;
  max: number;
}

export interface DecisionThresholdsWrite {
  thresholds: Record<string, number | null>;
}

const KEY = ["settings", "decision-thresholds"] as const;

/** Fetched only while `enabled` (the caller may view models). */
export function useDecisionThresholds(enabled = true) {
  return useQuery({
    queryKey: KEY,
    enabled,
    queryFn: () => api.get<DecisionThresholdsDTO>("/settings/decision-thresholds"),
  });
}

export function useUpdateDecisionThresholds() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: DecisionThresholdsWrite) =>
      api.put<DecisionThresholdsDTO>("/settings/decision-thresholds", body),
    onSuccess: (data) => qc.setQueryData(KEY, data),
  });
}
