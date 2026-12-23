// Which areas of a system the people of a department see without a login of
// their own there. Everything starts off; switching an area on asks first,
// because from then on everybody in the department sees all of its records.
import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { LoadFailed, LoadingLine, Warning } from "@/components/data-rights/states";
import { Switch } from "@/components/ui/switch";
import { useConfirm } from "@/hooks/use-confirm";
import {
  areaLabel,
  isKnownArea,
  refusalText,
  useDepartmentDataRights,
  useMayManageDataRights,
  useSwitchArea,
  type DepartmentSystem,
} from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";

export function DepartmentAreasPanel({ departmentId }: { departmentId: string }) {
  const t = useT();
  const may = useMayManageDataRights();
  const { data, isError, refetch } = useDepartmentDataRights(departmentId);
  const change = useSwitchArea(departmentId);
  const { confirm, ConfirmDialog } = useConfirm();
  if (!may) return null;

  async function switchArea(system: DepartmentSystem, area: string, released: boolean) {
    if (!data) return;
    if (released) {
      const names = {
        department: data.name,
        area: areaLabel(area, t),
        system: system.label,
      };
      const ok = await confirm({
        title: fill(t("Release {area}?", "{area} freigeben?"), names),
        description: fill(
          t(
            "Everyone in {department} will then see all records from {area} in {system}, also through Oscar and agents.",
            "Alle in {department} sehen dann alle Datensätze aus {area} in {system}, auch über Oscar und Agenten.",
          ),
          names,
        ),
        confirmLabel: t("Release", "Freigeben"),
        cancelLabel: t("Cancel", "Abbrechen"),
        destructive: false,
      });
      if (!ok) return;
    }
    change.mutate({ toolKey: system.toolKey, area, released });
  }

  return (
    <Panel className="p-5">
      {ConfirmDialog}
      <h3 className="font-serif text-lg">
        {t(
          "What the department may see without its own login",
          "Was die Abteilung ohne eigenen Login sehen darf",
        )}
      </h3>
      <p className="mt-1 text-sm text-muted-foreground">
        {t(
          "Whoever has their own login in a system sees there what the system allows them.",
          "Wer in einem System einen eigenen Login hat, sieht dort, was das System ihm erlaubt.",
        )}
      </p>
      <div className="mt-3">
        {isError && !data ? (
          <LoadFailed onRetry={() => void refetch()} />
        ) : !data ? (
          <LoadingLine />
        ) : data.systems.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {t("No system with data yet.", "Noch kein System mit Daten.")}
          </p>
        ) : (
          <div className="divide-y divide-border/60 rounded-md border border-border">
            {data.systems.map((system) => (
              <div
                key={system.toolKey}
                role="group"
                aria-label={system.label}
                className="space-y-2 px-3 py-3"
              >
                <div className="text-sm font-medium">{system.label}</div>
                {system.nameShared && (
                  <Warning>
                    {t(
                      "Several systems have this name, so nothing can be released. Rename one of them first.",
                      "Mehrere Systeme haben diesen Namen, deshalb lässt sich nichts freigeben. Benenne zuerst eines davon um.",
                    )}
                  </Warning>
                )}
                {system.areas.length === 0 && (
                  <p className="text-xs text-muted-foreground">
                    {t(
                      "Nothing can be released for this system.",
                      "Für dieses System lässt sich nichts freigeben.",
                    )}
                  </p>
                )}
                <div className="flex flex-wrap gap-x-5 gap-y-2">
                  {system.areas.map(({ area, released }) => (
                    <label key={area} className="inline-flex items-center gap-2 text-sm">
                      <Switch
                        checked={released}
                        // An area this app cannot name can only be switched off:
                        // nobody could tell what they would release.
                        disabled={
                          system.nameShared || change.isPending || (!released && !isKnownArea(area))
                        }
                        onCheckedChange={(next) => void switchArea(system, area, next)}
                        aria-label={areaLabel(area, t)}
                      />
                      {areaLabel(area, t)}
                    </label>
                  ))}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
      {change.isError && (
        <p role="alert" className="mt-3 text-sm text-destructive">
          {t("Not saved.", "Nicht gespeichert.")} {refusalText(change.error, t)}
        </p>
      )}
    </Panel>
  );
}
