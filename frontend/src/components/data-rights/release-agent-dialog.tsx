// For each system of the agent, what it answers whom with whatever they may see
// otherwise. "Bewusst freigeben" saves the systems one by one and only then ends
// the review; from the agent's page the same dialog only saves. Only what the
// person changed is sent, held against what they saw.
import { useState } from "react";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";

import { fill } from "@/components/connections/texts";
import { SchedulesGoOn, UnmarkedWebhooks } from "@/components/data-rights/automatic-work";
import { Warning } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  ALL_AREAS,
  areaLabel,
  areaList,
  isKnownArea,
  nameSharedText,
  refusalText,
  ReleaseFailed,
  ReleaseStale,
  sameRelease,
  useReleaseAgent,
  type AgentDataRights,
  type AgentRelease,
  type Named,
  type ReviewedSystem,
} from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";

const hasAudience = (one: AgentRelease) => one.departmentIds.length > 0 || one.conversations;
const isComplete = (one: AgentRelease) => one.areas.length > 0 && hasAudience(one);
const isEmpty = (one: AgentRelease) => one.areas.length === 0 && !hasAudience(one);

function toggled(list: string[], entry: string, on: boolean): string[] {
  const others = list.filter((one) => one !== entry);
  return on ? [...others, entry] : others;
}

const stored = (agent: AgentDataRights) =>
  Object.fromEntries(agent.systems.map((one) => [one.toolKey, one.release]));

export function ReleaseAgentDialog({
  agent,
  teams,
  endReview,
  onClose,
}: {
  agent: AgentDataRights;
  /** The organisation's live departments, as far as they have arrived. */
  teams: Named[];
  /** Whether saving ends the agent's review; not without a running one. */
  endReview: boolean;
  onClose: () => void;
}) {
  const t = useT();
  const release = useReleaseAgent();
  // The agent as this person sees it stored: when they opened the dialog, and
  // after a try that saved something or found it changed, how it was then.
  const [saw, setSaw] = useState(agent);
  const [chosen, setChosen] = useState(() => stored(agent));
  const reviewed = saw.reviewUntil !== null;
  const ends = endReview && reviewed;
  const open = saw.systems.filter((one) => !one.nameShared);
  const states = open.map((one) => chosen[one.toolKey]);
  const changed = open
    .filter((one) => !sameRelease(one.release, chosen[one.toolKey]))
    .map((system) => ({ system, release: chosen[system.toolKey] }));
  const ready =
    (ends ? states.some(isComplete) : changed.length > 0) &&
    states.every((one) => isComplete(one) || isEmpty(one));

  function save() {
    release.mutate(
      { saw, changed, endReview: ends },
      {
        onSuccess: () => {
          toast.success(
            fill(t("Releases for {agent} saved", "Freigaben für {agent} gespeichert"), {
              agent: agent.name,
            }),
          );
          onClose();
        },
        onError: (error) => {
          if (error instanceof ReleaseStale && error.now) {
            setSaw(error.now);
            setChosen(stored(error.now));
          } else if (error instanceof ReleaseFailed) {
            setSaw((before) => ({
              ...before,
              systems: before.systems.map((one) =>
                error.saved.includes(one.toolKey) ? { ...one, release: chosen[one.toolKey] } : one,
              ),
            }));
          }
        },
      },
    );
  }

  return (
    <Dialog open onOpenChange={(next) => !next && !release.isPending && onClose()}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>
            {fill(
              ends
                ? t("Release {agent} on purpose", "{agent} bewusst freigeben")
                : t("Releases of {agent}", "Freigaben von {agent}"),
              { agent: agent.name },
            )}
          </DialogTitle>
          <DialogDescription>
            {fill(
              t(
                "Whoever you choose here gets these data through {agent}, even without a login of their own.",
                "Wen du hier auswählst, der bekommt diese Daten über {agent}, auch ohne eigenen Login.",
              ),
              { agent: agent.name },
            )}{" "}
            {reviewed &&
              !ends &&
              fill(
                t(
                  "The review goes on afterwards. Until it ends, everyone who may ask {agent} still gets everything.",
                  "Die Prüfung läuft danach weiter. Bis sie endet, bekommt jeder, der {agent} fragen darf, noch alles.",
                ),
                { agent: agent.name },
              )}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          {saw.systems.map((system) => (
            <SystemBlock
              key={system.toolKey}
              agent={saw}
              system={system}
              teams={teams}
              value={chosen[system.toolKey]}
              disabled={release.isPending}
              onChange={(next) => setChosen((all) => ({ ...all, [system.toolKey]: next }))}
            />
          ))}
        </div>
        <UnmarkedWebhooks agent={saw} newTab />
        <div className="text-xs text-muted-foreground">
          <SchedulesGoOn />
        </div>
        {release.isError && <Failure agent={agent.name} ends={ends} error={release.error} />}
        <DialogFooter className="gap-2">
          <Button variant="outline" disabled={release.isPending} onClick={onClose}>
            {t("Cancel", "Abbrechen")}
          </Button>
          <Button disabled={!ready || release.isPending} onClick={save}>
            {release.isPending && <Loader2 className="size-4 animate-spin" aria-hidden />}
            {ends
              ? t("Release and end the review", "Freigeben und Prüfung beenden")
              : t("Save", "Speichern")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function Failure({ agent, ends, error }: { agent: string; ends: boolean; error: unknown }) {
  const t = useT();
  return (
    <div role="alert" className="text-sm text-destructive">
      <FailureText agent={agent} ends={ends} error={error} t={t} />
    </div>
  );
}

function FailureText({
  agent,
  ends,
  error,
  t,
}: {
  agent: string;
  ends: boolean;
  error: unknown;
  t: ReturnType<typeof useT>;
}) {
  const nothing = t("Nothing was saved.", "Gespeichert wurde nichts.");
  if (error instanceof ReleaseStale) {
    const what =
      error.why === "changed"
        ? t(
            "Somebody changed the releases meanwhile.",
            "Jemand hat die Freigaben inzwischen geändert.",
          )
        : fill(
            t(
              "The review of {agent} has ended meanwhile.",
              "Die Prüfung von {agent} ist inzwischen beendet.",
            ),
            { agent },
          );
    const shown = error.now
      ? t("This is how it is now.", "Hier steht der jetzige Stand.")
      : t(
          "How it is now could not be loaded. Close this and open it again.",
          "Der jetzige Stand ließ sich nicht laden. Schließe das Fenster und öffne es neu.",
        );
    const saved =
      error.saved.length > 0
        ? fill(t("Saved already: {systems}.", "Schon gespeichert: {systems}."), {
            systems: error.saved.join(", "),
          })
        : nothing;
    return (
      <p>
        {what} {shown} {saved}
      </p>
    );
  }
  if (!(error instanceof ReleaseFailed))
    return (
      <p>
        {nothing} {refusalText(error, t)}
      </p>
    );
  if (error.failed.length === 0)
    return (
      <p>
        {t(
          "The releases are saved, but the review still runs.",
          "Die Freigaben sind gespeichert, aber die Prüfung läuft noch.",
        )}{" "}
        {refusalText(error.ending, t)}
      </p>
    );
  return (
    <>
      <p>
        {ends
          ? t(
              "Not everything was saved, so the review goes on. Not saved:",
              "Nicht alles wurde gespeichert, deshalb läuft die Prüfung weiter. Nicht gespeichert:",
            )
          : t("Not everything was saved. Missing:", "Nicht alles wurde gespeichert. Es fehlt:")}
      </p>
      <ul className="list-inside list-disc">
        {error.failed.map((one) => (
          <li key={one.label}>
            {one.label}: {refusalText(one.error, t)}
          </li>
        ))}
      </ul>
    </>
  );
}

function Check({
  label,
  checked,
  disabled,
  onChange,
}: {
  label: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (on: boolean) => void;
}) {
  return (
    <label className="inline-flex items-center gap-2 text-sm">
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
        className="size-4 accent-[var(--primary)]"
      />
      {label}
    </label>
  );
}

function SystemBlock({
  agent,
  system,
  teams,
  value,
  disabled,
  onChange,
}: {
  agent: AgentDataRights;
  system: ReviewedSystem;
  teams: Named[];
  value: AgentRelease;
  disabled: boolean;
  onChange: (next: AgentRelease) => void;
}) {
  const t = useT();
  const everything = value.areas.includes(ALL_AREAS);
  const listed = system.areas.filter((area) => area !== ALL_AREAS);
  // One stored earlier that the system no longer lists stays to be taken out.
  const areas = [...new Set([...listed, ...value.areas.filter((area) => area !== ALL_AREAS)])];
  const asking = new Map(agent.departments.map((one) => [one.id, one]));
  const known: Named[] = [...agent.departments, ...teams.filter((one) => !asking.has(one.id))];
  // What is stored for a department nobody can name is shown all the same.
  const unnamed = system.release.departmentIds.filter((id) => !known.some((one) => one.id === id));
  const departments = [
    ...known,
    ...unnamed.map((id) => ({ id, name: t("Another department", "Eine andere Abteilung") })),
  ];
  const chosenNames = departments
    .filter((one) => value.departmentIds.includes(one.id))
    .map((one) => one.name);

  return (
    <fieldset disabled={disabled} className="space-y-3 rounded-md border border-border p-3">
      <legend className="px-1 text-sm font-medium">{system.label}</legend>
      {system.nameShared ? (
        <Warning>
          <p>{nameSharedText(t)}</p>
          <p>
            {fill(
              agent.reviewUntil !== null
                ? t(
                    "Once the review has ended, whoever asks {agent} gets from this system only what their own login shows.",
                    "Ist die Prüfung beendet, bekommt aus diesem System jeder, der {agent} fragt, nur, was der eigene Login zeigt.",
                  )
                : t(
                    "Whoever asks {agent} gets from this system only what their own login shows.",
                    "Wer {agent} fragt, bekommt aus diesem System nur, was der eigene Login zeigt.",
                  ),
              { agent: agent.name },
            )}
          </p>
        </Warning>
      ) : (
        <>
          <div className="space-y-1.5">
            <div className="text-xs text-muted-foreground">{t("What", "Was")}</div>
            <div className="flex flex-wrap gap-x-4 gap-y-1.5">
              {areas.map((area) => (
                <Check
                  key={area}
                  label={areaLabel(area, t)}
                  checked={everything || value.areas.includes(area)}
                  // Nobody could tell what they would release.
                  disabled={everything || (!isKnownArea(area) && !value.areas.includes(area))}
                  onChange={(on) => onChange({ ...value, areas: toggled(value.areas, area, on) })}
                />
              ))}
              <Check
                label={
                  listed.length > 0
                    ? t(
                        "Everything, also what belongs to no area",
                        "Alles, auch was zu keinem Bereich gehört",
                      )
                    : areaLabel(ALL_AREAS, t)
                }
                checked={everything}
                onChange={(on) => onChange({ ...value, areas: on ? [ALL_AREAS] : [] })}
              />
            </div>
          </div>
          <div className="space-y-1.5">
            <div className="text-xs text-muted-foreground">{t("For whom", "Für wen")}</div>
            <div className="flex flex-wrap gap-x-4 gap-y-1.5">
              {departments.map((one) => {
                const counted = asking.get(one.id);
                return (
                  <Check
                    key={one.id}
                    label={
                      counted
                        ? fill(
                            t(
                              "{name} ({n} of {all} can ask)",
                              "{name} ({n} von {all} können fragen)",
                            ),
                            {
                              name: one.name,
                              n: String(counted.canAsk),
                              all: String(counted.members),
                            },
                          )
                        : one.name
                    }
                    checked={value.departmentIds.includes(one.id)}
                    onChange={(on) =>
                      onChange({
                        ...value,
                        departmentIds: toggled(value.departmentIds, one.id, on),
                      })
                    }
                  />
                );
              })}
              <Check
                label={t("People from outside", "Personen von außen")}
                checked={value.conversations}
                onChange={(conversations) => onChange({ ...value, conversations })}
              />
            </div>
          </div>
          {value.conversations && (
            <Warning role="alert">
              {fill(
                t(
                  "Anybody who writes to {agent} can get all of these data, not only what concerns them.",
                  "Jeder, der {agent} schreibt, kann alle diese Daten bekommen, nicht nur seine eigenen.",
                ),
                { agent: agent.name },
              )}
            </Warning>
          )}
          <Outcome
            agent={agent.name}
            system={system.label}
            value={value}
            departments={chosenNames}
          />
          {!isEmpty(value) && !isEmpty(system.release) && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => onChange({ areas: [], departmentIds: [], conversations: false })}
            >
              {t("Withdraw", "Zurücknehmen")}
            </Button>
          )}
        </>
      )}
    </fieldset>
  );
}

/** What the choice means, or what it still lacks. */
function Outcome({
  agent,
  system,
  value,
  departments,
}: {
  agent: string;
  system: string;
  value: AgentRelease;
  departments: string[];
}) {
  const t = useT();
  let text: string | null = null;
  if (isEmpty(value)) {
    text = t(
      "Nothing chosen: here only people's own logins and their departments' releases will count.",
      "Nichts gewählt: Hier zählen dann nur eigene Logins und die Freigaben der Abteilungen.",
    );
  } else if (!hasAudience(value)) {
    text = t("Choose who gets the data.", "Wähle, wer die Daten bekommt.");
  } else if (value.areas.length === 0) {
    text = t("Choose at least one area.", "Wähle mindestens einen Bereich.");
  } else if (departments.length > 0) {
    text = fill(
      t(
        "Whoever in {departments} can ask {agent} then gets: {areas} in {system}.",
        "Wer in {departments} {agent} fragen kann, bekommt dann: {areas} in {system}.",
      ),
      { departments: departments.join(", "), agent, areas: areaList(value.areas, t), system },
    );
  }
  return text && <p className="text-xs text-muted-foreground">{text}</p>;
}
