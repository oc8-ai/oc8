// Settings: "Allow scripts in previews". The chat shows an answer's HTML
// artifacts in a sandboxed frame, without scripts until the person runs
// them; turned off, nobody can, and every preview stays static.
// (The API field keeps its name, `runScripts`.)
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { Switch } from "@/components/ui/switch";
import { useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { usePreviewSettings, useUpdatePreviewSettings } from "@/lib/preview-settings";

export function PreviewScriptsSetting() {
  const t = useT();
  const may = useMay();
  const { data } = usePreviewSettings();
  const update = useUpdatePreviewSettings();
  const canManage = may("settings:manage");

  async function save(runScripts: boolean) {
    try {
      await update.mutateAsync({ runScripts });
      toast.success(t("Preview setting saved", "Vorschau-Einstellung gespeichert"));
    } catch {
      toast.error(
        t(
          "Could not save the preview setting.",
          "Vorschau-Einstellung konnte nicht gespeichert werden.",
        ),
      );
    }
  }

  return (
    <Panel id="previews" className="p-5">
      <h3 className="font-serif text-lg">{t("Chat previews", "Vorschauen im Chat")}</h3>
      <div className="mt-3 flex items-center gap-3">
        <Switch
          aria-label={t("Allow scripts in previews", "Skripte in Vorschauen erlauben")}
          checked={data?.runScripts ?? true}
          disabled={!canManage || !data || update.isPending}
          onCheckedChange={(runScripts) => void save(runScripts)}
        />
        <span className="text-sm">
          {t("Allow scripts in previews", "Skripte in Vorschauen erlauben")}
        </span>
      </div>
      <p className="mt-2 text-xs text-muted-foreground">
        {t(
          "Pages, apps and diagrams the assistant writes open beside the chat in a sandbox without network access, without their scripts. On, people can run a preview's scripts with Run scripts; off, previews always stay without scripts and Python cannot run.",
          "Seiten, Apps und Diagramme, die der Assistent schreibt, öffnen sich neben dem Chat in einer Sandbox ohne Netzwerkzugriff, ohne ihre Skripte. Eingeschaltet können Personen die Skripte einer Vorschau mit „Skripte ausführen“ starten; ausgeschaltet bleiben Vorschauen immer ohne Skripte und Python kann nicht laufen.",
        )}{" "}
        {t(
          "Open previews pick this up within a minute.",
          "Offene Vorschauen übernehmen das innerhalb einer Minute.",
        )}
      </p>
    </Panel>
  );
}
