import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { ApplyBadge } from "@/components/apply-badge";
import { Switch } from "@/components/ui/switch";
import { useT } from "@/lib/i18n";
import { useSetAgentLearning, type AgentDetail } from "@/lib/hooks-agent-detail";

/** The "Aus Ergebnissen lernen" help: what learning does and that the
 *  lessons are shown here, changeable and deletable. */
function useLearningHelp(): string {
  const t = useT();
  return t(
    "When a run is rejected, corrected or rated poorly, the agent draws a lesson from it and remembers it. You see every lesson here and can change or delete it.",
    "Wenn ein Lauf abgelehnt, korrigiert oder schlecht bewertet wird, zieht der Agent daraus eine Lehre und merkt sie sich. Du siehst jede Lehre hier und kannst sie ändern oder löschen.",
  );
}

// An agent's "Aus Ergebnissen lernen" switch (`agent.learn_from_outcomes`,
// `PUT /agents/{id}/learning`): not versioned, effective at once. Switching it
// off keeps what the agent already learned.
export function AgentLearningSwitch({
  agent,
  mayManage,
}: {
  agent: Pick<AgentDetail, "id" | "learnFromOutcomes">;
  mayManage: boolean;
}) {
  const t = useT();
  const help = useLearningHelp();
  const save = useSetAgentLearning(agent.id);
  const enabled = agent.learnFromOutcomes !== false;
  const label = t("Learn from outcomes", "Aus Ergebnissen lernen");

  function onChange(next: boolean) {
    save.mutate(
      { enabled: next },
      {
        onSuccess: () =>
          toast.success(
            next
              ? t("The agent learns from outcomes", "Der Agent lernt aus Ergebnissen")
              : t(
                  "The agent no longer learns from outcomes",
                  "Der Agent lernt nicht mehr aus Ergebnissen",
                ),
          ),
        onError: (error) =>
          toast.error(t("Couldn't save the setting", "Einstellung nicht gespeichert"), {
            description: error instanceof Error ? error.message : String(error),
          }),
      },
    );
  }

  return (
    <Panel className="p-5">
      <div className="flex items-center gap-3">
        <Switch
          aria-label={label}
          checked={enabled}
          disabled={!mayManage || save.isPending}
          onCheckedChange={onChange}
        />
        <span className="text-sm font-medium">{label}</span>
      </div>
      <ApplyBadge when="now" className="mt-2" />
      <p className="mt-2 text-xs text-muted-foreground">{help}</p>
    </Panel>
  );
}
