// "Pausieren" / "Fortsetzen" for an agent (agent control design §2): while
// paused nothing starts it automatically (schedule, webhook, events, Copilot
// follow-ups); a person may still chat with it or run it by hand.
//
// Paused is the server's `paused`, not the display status: a new agent's
// "stopped" shows as paused without being one. A pause the budget set can
// only be lifted by the budget; resuming it is refused with `budget_paused`.
import { Pause, Play } from "lucide-react";
import { toast } from "sonner";
import { ApiError } from "@/lib/api";
import { useAgentLifecycle } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

function isBudgetPaused(error: unknown): boolean {
  if (!(error instanceof ApiError) || error.status !== 409) return false;
  const detail = (error.body as { detail?: { error?: unknown } } | undefined)?.detail;
  return detail?.error === "budget_paused" || error.message.includes("budget_paused");
}

export function AgentPauseButton({
  agent,
  mayManage,
  compact = false,
}: {
  agent: { id: string; name: string; paused?: boolean };
  /** Write rights for this agent: without them there is no button. */
  mayManage: boolean;
  /** The smaller look of a list row. */
  compact?: boolean;
}) {
  const t = useT();
  const lifecycle = useAgentLifecycle();
  if (!mayManage) return null;
  const paused = !!agent.paused;

  function toggle() {
    lifecycle.mutate(
      { agentId: agent.id, action: paused ? "start" : "pause" },
      {
        onSuccess: () =>
          toast.success(
            paused
              ? t(`${agent.name} resumed`, `${agent.name} fortgesetzt`)
              : t(`${agent.name} paused`, `${agent.name} pausiert`),
            {
              description: paused
                ? undefined
                : t(
                    "Nothing starts it automatically now. You can still chat with it.",
                    "Nichts startet ihn jetzt automatisch. Du kannst weiter mit ihm chatten.",
                  ),
            },
          ),
        onError: (error) =>
          toast.error(
            isBudgetPaused(error)
              ? t(
                  "The agent is paused because of its budget — raise the budget to resume it.",
                  "Der Agent ist wegen des Budgets pausiert — erhöhe das Budget, um ihn fortzusetzen.",
                )
              : paused
                ? t("Couldn't resume the agent", "Agent konnte nicht fortgesetzt werden")
                : t("Couldn't pause the agent", "Agent konnte nicht pausiert werden"),
          ),
      },
    );
  }

  const Icon = paused ? Play : Pause;
  return (
    <button
      type="button"
      onClick={toggle}
      disabled={lifecycle.isPending}
      title={
        paused
          ? t("Let schedules and triggers start it again", "Zeitplan und Auslöser wieder zulassen")
          : t("Stop automatic starts", "Automatische Starts anhalten")
      }
      className={cn(
        "inline-flex items-center gap-1.5 rounded-md border border-border text-muted-foreground transition hover:border-primary/50 hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50",
        compact ? "px-2.5 py-1 text-xs" : "px-2.5 py-2 text-sm",
      )}
    >
      <Icon className={compact ? "h-3.5 w-3.5" : "h-4 w-4"} aria-hidden />
      {paused ? t("Resume", "Fortsetzen") : t("Pause", "Pausieren")}
    </button>
  );
}
