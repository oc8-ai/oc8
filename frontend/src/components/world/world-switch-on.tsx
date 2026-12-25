// "Add to the company overview": what taking a connected system in would read
// and, first of all, who sees it. A step of the connect window and, for a
// system connected before, a window of its own on Connections.
import { Link } from "@tanstack/react-router";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";

import { fill } from "@/components/connections/texts";
import { LoadingLine, Warning } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { areaLabel, nameSharedText } from "@/lib/data-rights-api";
import { useLang, useT } from "@/lib/i18n";
import {
  type LoginChoice,
  type WorldAreaPreview,
  type WorldPreview,
  useSwitchOnSource,
  useWorldPreview,
} from "@/lib/world-api";
import { formatCount, kindLabel, problemText, worldErrorText } from "./world-texts";

/** Nobody sees anything yet, and where that is changed. */
export function NotReleased() {
  const t = useT();
  return (
    <Warning>
      <p>
        {t(
          "No department may see this data yet. Open a department and release it there under Connections.",
          "Noch darf keine Abteilung diese Daten sehen. Öffne eine Abteilung und gib sie dort unter Verbindungen frei.",
        )}
      </p>
      <Link to="/departments" className="font-medium text-primary hover:underline">
        {t("Go to the departments", "Zu den Abteilungen")}
      </Link>
    </Warning>
  );
}

function WhoSees({ preview }: { preview: WorldPreview }) {
  const t = useT();
  const released = preview.areas.some((area) => area.departments.length > 0);
  return (
    <section
      aria-label={t("Who sees it now", "Wer es jetzt sieht")}
      className="space-y-2 rounded-md border border-border px-3 py-3"
    >
      <h3 className="text-sm font-medium">{t("Who sees it now", "Wer es jetzt sieht")}</h3>
      {preview.nameShared ? (
        <Warning>{nameSharedText(t)}</Warning>
      ) : !released ? (
        <NotReleased />
      ) : (
        <ul className="space-y-1 text-sm">
          {preview.areas.map(({ area, departments }) => (
            <li key={area}>
              <span className="font-medium">{areaLabel(area, t)}:</span>{" "}
              {departments.length > 0
                ? fill(t("everyone in {departments}", "alle in {departments}"), {
                    departments: departments.map((one) => one.name).join(", "),
                  })
                : t("no department", "keine Abteilung")}
            </li>
          ))}
        </ul>
      )}
      <p className="text-xs text-muted-foreground">
        {t(
          "Anyone with their own login to the system sees what the system allows them. Administrators see nothing extra.",
          "Wer einen eigenen Zugang zum System hat, sieht, was das System ihm erlaubt. Administratoren sehen nichts zusätzlich.",
        )}
      </p>
    </section>
  );
}

/** One line per word for a kind: a system may keep one in several lists. */
function counted(area: WorldAreaPreview, label: (kind: string) => string) {
  const counts = new Map<string, number>();
  for (const { kind, count } of area.kinds) {
    if (count !== null) counts.set(label(kind), (counts.get(label(kind)) ?? 0) + count);
  }
  return [...counts];
}

function WhatIsRead({ preview }: { preview: WorldPreview }) {
  const t = useT();
  const { lang } = useLang();
  return (
    <section aria-label={t("What is read", "Was gelesen wird")} className="space-y-2">
      <h3 className="text-sm font-medium">{t("What is read", "Was gelesen wird")}</h3>
      <ul className="space-y-1 text-sm">
        {preview.areas.map((area) => (
          <li key={area.area}>
            <span className="font-medium">{areaLabel(area.area, t)}</span>
            <ul className="text-muted-foreground">
              {counted(area, (kind) => kindLabel(kind, t)).map(([label, count]) => (
                <li key={label}>
                  {fill(t("{kind}: up to {count}", "{kind}: bis zu {count}"), {
                    kind: label,
                    count: formatCount(count, lang),
                  })}
                </li>
              ))}
              {area.kinds
                .filter((one) => one.count === null)
                .map((one) => (
                  <li key={one.entity}>
                    {kindLabel(one.kind, t)}: {problemText(one.problem, t)}
                  </li>
                ))}
            </ul>
          </li>
        ))}
      </ul>
      <p className="text-xs text-muted-foreground">
        {t(
          "oc8 keeps names, status, dates and a few details such as an email address or an amount. It does not keep notes, attachments or full texts, and it changes nothing in the system.",
          "oc8 merkt sich Namen, Status, Zeitangaben und wenige Angaben wie E-Mail-Adresse oder Betrag. Notizen, Anhänge und ganze Texte merkt es sich nicht, und es ändert nichts im System.",
        )}
      </p>
    </section>
  );
}

export interface WorldSwitchOnProps {
  connectionId: string;
  /** The system's name for people. */
  system: string;
  login: LoginChoice;
  loginName: string;
  /** Switched on, or "Not now". */
  onDone: () => void;
}

export function WorldSwitchOn({
  connectionId,
  system,
  login,
  loginName,
  onDone,
}: WorldSwitchOnProps) {
  const t = useT();
  const preview = useWorldPreview(connectionId, login);
  const switchOn = useSwitchOnSource();

  const add = async () => {
    try {
      await switchOn.mutateAsync({ connectionId, ...login });
    } catch {
      // Shown below.
      return;
    }
    toast.success(
      fill(
        t(
          "{system} is being added to the company overview. See how far it is under Connections, Organisation.",
          "{system} kommt in die Firmenübersicht. Wie weit es ist, siehst du unter Verbindungen, Organisation.",
        ),
        { system },
      ),
    );
    onDone();
  };

  return (
    <div className="space-y-5">
      {preview.isFetching ? (
        <LoadingLine
          text={t(
            "Checking what would be read. This can take a minute …",
            "Prüfe, was gelesen würde. Das kann eine Minute dauern …",
          )}
        />
      ) : preview.data ? (
        <>
          <WhoSees preview={preview.data} />
          <WhatIsRead preview={preview.data} />
          <section aria-label={t("Login", "Zugang")} className="space-y-1">
            <h3 className="text-sm font-medium">{t("Login", "Zugang")}</h3>
            <p className="text-sm">{loginName}</p>
            <p className="text-xs text-muted-foreground">
              {t(
                "Best is a login that can only read.",
                "Am besten ist ein Zugang, der nur lesen darf.",
              )}
            </p>
          </section>
        </>
      ) : (
        <div role="alert" className="space-y-3">
          <p className="text-sm text-destructive">{worldErrorText(preview.error, t)}</p>
          <Button size="sm" variant="outline" onClick={() => void preview.refetch()}>
            {t("Try again", "Erneut versuchen")}
          </Button>
        </div>
      )}

      {switchOn.isError && (
        <p role="alert" className="text-sm text-destructive">
          {worldErrorText(switchOn.error, t)}
        </p>
      )}

      <div className="flex flex-wrap justify-end gap-2">
        <Button variant="outline" disabled={switchOn.isPending} onClick={onDone}>
          {t("Not now", "Jetzt nicht")}
        </Button>
        <Button
          // Nobody switches on what they could not read about first.
          disabled={!preview.data || preview.isFetching || switchOn.isPending}
          aria-busy={switchOn.isPending || undefined}
          onClick={() => void add()}
        >
          {switchOn.isPending && <Loader2 className="animate-spin" aria-hidden />}
          {t("Add to the company overview", "In die Firmenübersicht aufnehmen")}
        </Button>
      </div>
    </div>
  );
}

/** The step's heading, the same in both windows. */
export function WorldSwitchOnHeader({ system }: { system: string }) {
  const t = useT();
  return (
    <DialogHeader>
      <DialogTitle>
        {t("Add to the company overview", "In die Firmenübersicht aufnehmen")}
      </DialogTitle>
      <DialogDescription>
        {fill(
          t(
            "The company overview shows which records {system} has and what belongs together. Everyone sees only what they may see.",
            "Die Firmenübersicht zeigt, welche Datensätze es in {system} gibt und was zusammengehört. Jeder sieht nur, was er sehen darf.",
          ),
          { system },
        )}
      </DialogDescription>
    </DialogHeader>
  );
}

export function WorldSwitchOnDialog(props: WorldSwitchOnProps) {
  return (
    <Dialog open onOpenChange={(open) => !open && props.onDone()}>
      <DialogContent className="max-h-[90vh] max-w-lg overflow-y-auto">
        <WorldSwitchOnHeader system={props.system} />
        <WorldSwitchOn {...props} />
      </DialogContent>
    </Dialog>
  );
}
