// Settings: whether agents and the Copilot learn from outcomes at all
// (`GET/PUT /settings/learning`). Above every agent's own "Aus Ergebnissen
// lernen" switch: off here, nothing learns. What was learned stays.
import { GraduationCap } from "lucide-react";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { Switch } from "@/components/ui/switch";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { useLearningSetting, useUpdateLearningSetting } from "@/lib/learning";

export function LearningSetting() {
  const t = useT();
  const may = useMay();
  const canManage = may("settings:manage");
  const { data, isLoading } = useLearningSetting();
  const update = useUpdateLearningSetting();
  const label = t("Learn from outcomes", "Aus Ergebnissen lernen");

  function onChange(next: boolean) {
    update.mutate(
      { enabled: next },
      {
        onSuccess: () =>
          toast.success(
            next
              ? t("Agents learn from outcomes", "Agents lernen aus Ergebnissen")
              : t(
                  "Agents no longer learn from outcomes",
                  "Agents lernen nicht mehr aus Ergebnissen",
                ),
          ),
        onError: () => toast.error(t("Couldn't save the setting", "Einstellung nicht gespeichert")),
      },
    );
  }

  return (
    <Panel id="learning" className="p-5">
      <header className="flex items-start gap-3">
        <div className="grid h-9 w-9 place-items-center rounded-md bg-primary/15 text-primary">
          <GraduationCap className="h-4 w-4" aria-hidden />
        </div>
        <div>
          <h3 className="font-serif text-lg">{t("Learning", "Lernen")}</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {t(
              "When a run is rejected, corrected or rated poorly, the agent draws a lesson from it and remembers it. Each agent's editors see its lessons on its Memory tab; each person sees their Copilot's under Notes.",
              "Wenn ein Lauf abgelehnt, korrigiert oder schlecht bewertet wird, zieht der Agent daraus eine Lehre und merkt sie sich. Wer einen Agenten bearbeiten darf, sieht seine Lehren im Tab Gedächtnis; die deines Copilots siehst du unter Notizen.",
            )}
          </p>
        </div>
      </header>
      <div className="mt-4 flex items-center gap-3">
        <Switch
          aria-label={label}
          checked={data?.enabled ?? true}
          disabled={!canManage || isLoading || !data || update.isPending}
          onCheckedChange={onChange}
        />
        <span className="text-sm">{label}</span>
      </div>
      <p className="mt-2 text-xs text-muted-foreground">
        {t(
          "Off: no agent and no Copilot learns, whatever an agent's own switch says. What was already learned stays.",
          "Aus: Kein Agent und kein Copilot lernt, egal was beim Agenten selbst eingestellt ist. Was schon gelernt wurde, bleibt.",
        )}
      </p>
    </Panel>
  );
}
