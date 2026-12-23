// "Bewusst freigeben": for each system of the agent, what it answers whom with
// whatever they may see otherwise. Saves the systems one by one and only then
// ends the review.
import { useRef, useState } from "react";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";

import { fill } from "@/components/connections/texts";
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
  refusalText,
  ReleaseFailed,
  useReleaseAgent,
  type AgentRelease,
  type Named,
  type ReviewedAgent,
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

export function ReleaseAgentDialog({
  agent,
  teams,
  onClose,
}: {
  agent: ReviewedAgent;
  /** The organisation's live departments, as far as they have arrived. */
  teams: Named[];
  onClose: () => void;
}) {
  const t = useT();
  const release = useReleaseAgent();
  const [chosen, setChosen] = useState<Record<string, AgentRelease>>(() =>
    Object.fromEntries(agent.systems.map((one) => [one.toolKey, one.release])),
  );
  // Systems something may be saved for: stored before, or sent by an earlier
  // try. Emptied, they are sent once more to withdraw it.
  const saved = useRef(
    new Set(agent.systems.filter((one) => !isEmpty(one.release)).map((one) => one.toolKey)),
  );
  const open = agent.systems.filter((one) => !one.nameShared);
  const states = open.map((one) => chosen[one.toolKey]);
  const ready = states.some(isComplete) && states.every((one) => isComplete(one) || isEmpty(one));

  function save() {
    const releases = open
      .filter(({ toolKey }) => isComplete(chosen[toolKey]) || saved.current.has(toolKey))
      .map(({ toolKey, label }) => ({ toolKey, label, release: chosen[toolKey] }));
    for (const { toolKey } of releases) saved.current.add(toolKey);
    release.mutate(
      { agentId: agent.id, releases },
      {
        onSuccess: () => {
          toast.success(
            fill(t("Releases for {agent} saved", "Freigaben für {agent} gespeichert"), {
              agent: agent.name,
            }),
          );
          onClose();
        },
      },
    );
  }

  return (
    <Dialog open onOpenChange={(next) => !next && !release.isPending && onClose()}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>
            {fill(t("Release {agent} on purpose", "{agent} bewusst freigeben"), {
              agent: agent.name,
            })}
          </DialogTitle>
          <DialogDescription>
            {fill(
              t(
                "Whoever you choose here gets these data through {agent}, even without a login of their own.",
                "Wen du hier auswählst, der bekommt diese Daten über {agent}, auch ohne eigenen Login.",
              ),
              { agent: agent.name },
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          {agent.systems.map((system) => (
            <SystemBlock
              key={system.toolKey}
              agent={agent}
              system={system}
              teams={teams}
              value={chosen[system.toolKey]}
              disabled={release.isPending}
              onChange={(next) => setChosen((all) => ({ ...all, [system.toolKey]: next }))}
            />
          ))}
        </div>
        {release.isError && <Failure error={release.error} />}
        <DialogFooter className="gap-2">
          <Button variant="outline" disabled={release.isPending} onClick={onClose}>
            {t("Cancel", "Abbrechen")}
          </Button>
          <Button disabled={!ready || release.isPending} onClick={save}>
            {release.isPending && <Loader2 className="size-4 animate-spin" aria-hidden />}
            {t("Release and end the review", "Freigeben und Prüfung beenden")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function Failure({ error }: { error: unknown }) {
  const t = useT();
  const failed = error instanceof ReleaseFailed ? error.failed : [];
  return (
    <div role="alert" className="text-sm text-destructive">
      {failed.length > 0 ? (
        <>
          <p>
            {t(
              "Not everything was saved, so the review goes on. Not saved:",
              "Nicht alles wurde gespeichert, deshalb läuft die Prüfung weiter. Nicht gespeichert:",
            )}
          </p>
          <ul className="list-inside list-disc">
            {failed.map((one) => (
              <li key={one.label}>
                {one.label}: {refusalText(one.error, t)}
              </li>
            ))}
          </ul>
        </>
      ) : (
        <p>
          {t(
            "The releases are saved, but the review still runs.",
            "Die Freigaben sind gespeichert, aber die Prüfung läuft noch.",
          )}{" "}
          {refusalText(error instanceof ReleaseFailed ? error.ending : error, t)}
        </p>
      )}
    </div>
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
  agent: ReviewedAgent;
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
          {t(
            "Several systems have this name, so nothing can be released. Rename one of them first.",
            "Mehrere Systeme haben diesen Namen, deshalb lässt sich nichts freigeben. Benenne zuerst eines davon um.",
          )}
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
                  "Anybody who writes to {agent} gets these data.",
                  "Jeder, der {agent} schreibt, bekommt diese Daten.",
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
