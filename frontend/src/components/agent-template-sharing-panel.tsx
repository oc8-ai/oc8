import { toast } from "sonner";
import { Panel } from "@/components/app-shell";
import { ApplyBadge } from "@/components/apply-badge";
import { Switch } from "@/components/ui/switch";
import { useT } from "@/lib/i18n";
import { useSetTemplateSharing, type AgentDetail } from "@/lib/hooks-agent-detail";

// "Share as an agent template": offers this agent to the organisation, where
// others can hire a copy of its published version. Not versioned, so it takes
// effect at once. The tenant Assistant cannot be shared (the server answers
// 409), so it gets no switch.
export function AgentTemplateSharingPanel({
  agent,
  mayManage,
  isTenantAssistant = false,
}: {
  agent: Pick<AgentDetail, "id" | "sharedAsTemplate">;
  mayManage: boolean;
  isTenantAssistant?: boolean;
}) {
  const t = useT();
  const save = useSetTemplateSharing(agent.id);
  if (isTenantAssistant) return null;

  const label = t(
    "Share as an agent template with the organisation",
    "Als Agentenvorlage für die Organisation freigeben",
  );

  function onChange(next: boolean) {
    save.mutate(
      { enabled: next },
      {
        onError: (error) =>
          toast.error(t("Couldn't save sharing", "Freigabe nicht gespeichert"), {
            description: error instanceof Error ? error.message : String(error),
          }),
      },
    );
  }

  return (
    <Panel className="p-5">
      <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
        {t("who can start from this agent", "wer von diesem Agenten ausgehen darf")}
      </div>
      <h3 className="mt-0.5 font-serif text-lg">{t("Template", "Vorlage")}</h3>
      <ApplyBadge when="now" className="mt-1" />
      <div className="mt-3 flex items-center gap-3">
        <Switch
          aria-label={label}
          checked={agent.sharedAsTemplate === true}
          disabled={!mayManage || save.isPending}
          onCheckedChange={onChange}
        />
        <span className="text-sm">{label}</span>
      </div>
      <p className="mt-2 text-xs text-muted-foreground">
        {t(
          "Others in your organisation see this agent as a template and can create a copy. They see its instructions and its persona — not your logins, your memory or your history. The published version is what gets copied.",
          "Andere in deiner Organisation sehen diesen Agenten als Vorlage und können eine Kopie anlegen. Sie sehen dabei seine Anweisungen und seine Persona — nicht deine Logins, dein Gedächtnis und deine Verläufe. Kopiert wird die veröffentlichte Version.",
        )}
      </p>
    </Panel>
  );
}
