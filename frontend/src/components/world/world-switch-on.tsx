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
import { useShown } from "@/hooks/use-shown";
import { areaLabel, nameSharedText } from "@/lib/data-rights-api";
import { useLang, useT } from "@/lib/i18n";
import {
  type LoginChoice,
  type WorldAreaPreview,
  type WorldPreview,
  type WorldProblem,
  useChangeSource,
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

const nothingReadable = (preview: WorldPreview) =>
  preview.areas.length > 0 &&
  preview.areas.every((area) => area.kinds.every((one) => one.count === null));

/** The kinds without an answer, by the reason: each is explained once. */
function unread(preview: WorldPreview, label: (kind: string) => string) {
  const found = new Map<WorldProblem | null, Set<string>>();
  for (const { kind, count, problem } of preview.areas.flatMap((area) => area.kinds)) {
    if (count === null) found.set(problem, (found.get(problem) ?? new Set()).add(label(kind)));
  }
  return [...found].map(([problem, kinds]) => ({ problem, kinds: [...kinds].join(", ") }));
}

function WhatIsRead({ preview, another }: { preview: WorldPreview; another: boolean }) {
  const t = useT();
  const { lang } = useLang();
  const areas = preview.areas.filter((area) => area.kinds.some((one) => one.count !== null));
  return (
    <section aria-label={t("What is read", "Was gelesen wird")} className="space-y-2">
      <h3 className="text-sm font-medium">{t("What is read", "Was gelesen wird")}</h3>
      <ul className="space-y-1 text-sm">
        {areas.map((area) => (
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
            </ul>
          </li>
        ))}
      </ul>
      {unread(preview, (kind) => kindLabel(kind, t)).map(({ problem, kinds }) => (
        <Warning key={problem}>
          <p>{`${kinds}: ${problemText(problem, t)}`}</p>
        </Warning>
      ))}
      {nothingReadable(preview) && (
        <p className="text-sm">
          {another
            ? t("This login can read nothing here.", "Dieser Zugang kann hier nichts lesen.")
            : t(
                "No records can be read, so there is nothing to add yet.",
                "Es lassen sich keine Datensätze lesen, also gibt es noch nichts aufzunehmen.",
              )}
        </p>
      )}
      <p className="text-xs text-muted-foreground">
        {t(
          "oc8 keeps names, status, dates and a few details such as an email address or an amount. It does not keep notes, attachments or full texts. For the overview, oc8 only reads.",
          "oc8 merkt sich Namen, Status, Zeitangaben und wenige Angaben wie E-Mail-Adresse oder Betrag. Notizen, Anhänge und ganze Texte merkt es sich nicht. Für die Übersicht liest oc8 nur.",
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
  /** Already in the overview: read it with this login from now on. */
  sourceId?: string;
  /** Switched on, or "Not now". */
  onDone: () => void;
}

export function WorldSwitchOn({
  connectionId,
  system,
  login,
  loginName,
  sourceId,
  onDone,
}: WorldSwitchOnProps) {
  const t = useT();
  const preview = useWorldPreview(connectionId, login);
  const switchOn = useSwitchOnSource();
  const change = useChangeSource(sourceId ?? "");
  const busy = switchOn.isPending || change.isPending;
  const error = switchOn.error ?? change.error;
  const shown = useShown();

  const add = async () => {
    try {
      if (sourceId) await change.mutateAsync(login);
      else await switchOn.mutateAsync({ connectionId, ...login });
    } catch (failure) {
      // Shown below, unless the window was closed meanwhile.
      if (!shown.current) toast.error(worldErrorText(failure, t));
      return;
    }
    toast.success(
      fill(
        sourceId
          ? t("{system} is read with the new login.", "{system} wird mit dem neuen Zugang gelesen.")
          : t(
              "{system} is being added to the company overview. See how far it is under Connections, Organisation.",
              "{system} kommt in die Firmenübersicht. Wie weit es ist, siehst du unter Verbindungen, Organisation.",
            ),
        { system },
      ),
    );
    if (shown.current) onDone();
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
          <WhatIsRead preview={preview.data} another={!!sourceId} />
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

      {preview.data?.elsewhere && !preview.isFetching && (
        <Warning>
          <p>
            {t(
              "This login leads to another address or database. The records read so far are then removed from the overview and read anew from there.",
              "Dieser Zugang führt zu einer anderen Adresse oder Datenbank. Die bisher gelesenen Datensätze werden dann aus der Übersicht entfernt und von dort neu eingelesen.",
            )}
          </p>
        </Warning>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {worldErrorText(error, t)}
        </p>
      )}

      <div className="flex flex-wrap justify-end gap-2">
        <Button variant="outline" disabled={busy} onClick={onDone}>
          {sourceId ? t("Cancel", "Abbrechen") : t("Not now", "Jetzt nicht")}
        </Button>
        <Button
          // Nobody switches on what they could not read about first.
          disabled={!preview.data || preview.isFetching || nothingReadable(preview.data) || busy}
          aria-busy={busy || undefined}
          onClick={() => void add()}
        >
          {busy && <Loader2 className="animate-spin" aria-hidden />}
          {sourceId
            ? t("Use this login", "Diesen Zugang nutzen")
            : t("Add to the company overview", "In die Firmenübersicht aufnehmen")}
        </Button>
      </div>
    </div>
  );
}

/** The step's heading, the same in both windows. */
export function WorldSwitchOnHeader({
  system,
  another = false,
}: {
  system: string;
  /** Another login for a system that is in it already. */
  another?: boolean;
}) {
  const t = useT();
  return (
    <DialogHeader>
      <DialogTitle>
        {another
          ? t("Use another login", "Anderen Zugang nutzen")
          : t("Add to the company overview", "In die Firmenübersicht aufnehmen")}
      </DialogTitle>
      <DialogDescription>
        {fill(
          t(
            "oc8 collects which records {system} has and recognises what belongs together. Agents and pages will use this step by step. Everyone sees only what they may see.",
            "oc8 sammelt, welche Datensätze es in {system} gibt, und erkennt, was zusammengehört. Agenten und Seiten nutzen das nach und nach. Jeder sieht nur, was er sehen darf.",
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
        <WorldSwitchOnHeader system={props.system} another={!!props.sourceId} />
        <WorldSwitchOn {...props} />
      </DialogContent>
    </Dialog>
  );
}
