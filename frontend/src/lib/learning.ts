// The organisation's switch for "agents learn from outcomes"
// (`GET/PUT /settings/learning`). Off: no agent and no Copilot learns from a
// run's outcome, whatever its own switch says. What was learned stays.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";

export interface LearningSettingDTO {
  enabled: boolean;
}

const LEARNING_KEY = ["settings", "learning"] as const;

export function useLearningSetting() {
  return useQuery({
    queryKey: LEARNING_KEY,
    queryFn: () => api.get<LearningSettingDTO>("/settings/learning"),
  });
}

export function useUpdateLearningSetting() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: LearningSettingDTO) =>
      api.put<LearningSettingDTO>("/settings/learning", body),
    onSuccess: (data) => qc.setQueryData(LEARNING_KEY, data),
  });
}
