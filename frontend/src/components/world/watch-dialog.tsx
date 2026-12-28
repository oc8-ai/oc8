// "Tell me when ...": making a watch at an entry or on a list. It stays mounted while it
// is closed, so that a slip does not lose what was chosen.
import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { onlineManager } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";

import { fill } from "@/components/connections/texts";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { useMaySomewhere } from "@/lib/governance-hooks";
import { useStartableAgents } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { isUnclear } from "@/lib/world-map-api";
import {
  useNewWatch,
  useWatchChoices,
  type WatchChoices,
  type WatchEvent,
  type WatchLink,
} from "@/lib/world-watch-api";
import { WhatToDo, WhichAgent } from "./commission-dialog";
import { Note } from "./thing-parts";
import {
  eventGroups,
  ownKindOf,
  listText,
  watchedKind,
  watchedKinds,
  watchEventText,
  type EventGroup,
  type WatchTarget,
} from "./watch-texts";
import {
  busyText,
  heldUpText,
  inOrder,
  nothingText,
  problemText,
  recordName,
  silentIn,
  silentText,
} from "./world-texts";

type T = (en: string, de: string) => string;

const mayBeThereText = (t: T) =>
  t(
    "An earlier try may have been saved. Look under “My watches” in the company overview.",
    "Ein früherer Versuch wurde vielleicht gespeichert. Sieh in der Firmenübersicht unter „Meine Beobachtungen“ nach.",
  );

/** What stood in the way, and what to do. Never the server's own words. `startsAgent`: only
 *  then a refusal can be about the agent. `mayBeThere`: an earlier try may have been saved,
 *  so that nobody makes a second one unawares. */
function refusalText(error: unknown, startsAgent: boolean, mayBeThere: boolean, t: T): string {
  const why = reasonText(error, startsAgent, t);
  return mayBeThere && !isUnclear(error) ? `${why} ${mayBeThereText(t)}` : why;
}

function reasonText(error: unknown, startsAgent: boolean, t: T): string {
  if (isUnclear(error)) {
    return t(
      "No clear answer came back. Look under “My watches” in the company overview whether it is there before you try again.",
      "Es kam keine klare Antwort. Sieh in der Firmenübersicht unter „Meine Beobachtungen“ nach, ob sie dort steht, bevor du es noch einmal versuchst.",
    );
  }
  const code = refusalCode(error);
  if (code === "nothing_to_see") {
    const silent = silentIn(error);
    return silent.length > 0 ? `${nothingText(t)} ${silentText(silent, t)}` : nothingText(t);
  }
  if (code === "too_many_watches") {
    return t(
      "You already have as many watches as you can. End one of them first.",
      "Du hast schon so viele Beobachtungen, wie möglich sind. Beende zuerst eine davon.",
    );
  }
  if (code === "not_offered") {
    return t(
      "Something of what you chose is no longer offered. Look at your choice again.",
      "Etwas von dem, was du gewählt hast, wird nicht mehr angeboten. Sieh dir deine Auswahl noch einmal an.",
    );
  }
  if (code === "only_by_own_login") {
    return t(
      "You see this only through your own login, and no agent is started by that. Let it tell you instead.",
      "Das siehst du nur über deinen eigenen Zugang, und damit wird kein Agent gestartet. Lass dir stattdessen Bescheid geben.",
    );
  }
  if (code === "agent_not_by_itself") {
    return t(
      "This agent can only be started by a person, because of the subscription its model runs on. Choose another one.",
      "Diesen Agenten kann nur ein Mensch starten, wegen des Abos, über das sein Modell läuft. Wähle einen anderen.",
    );
  }
  const { status } = error as ApiError;
  if (status === 429) return busyText(t);
  if (startsAgent && (status === 403 || status === 404)) {
    return t(
      "You can no longer start this agent. Choose another one.",
      "Diesen Agenten kannst du nicht mehr starten. Wähle einen anderen.",
    );
  }
  return problemText(null, t);
}

const isSame = (a: WatchEvent, b: WatchEvent) => a.kind === b.kind && a.what === b.what;
const keyOf = ({ kind, what }: WatchEvent) => `${kind}.${what}`;

function targetText(target: WatchTarget, t: T): string {
  if (target.on === "list") return listText(target.listKind, target.openOnly, t);
  const { name, records } = target.thing;
  const record = records.find((one) => one.refId === target.refId);
  return records.length > 1 && record ? recordName(record) : name;
}

/** It never makes another watch than the one it shows: what was chosen and is no longer offered
 *  stays in sight, says so, and holds the button back until the person has changed it. */
export function WatchDialog({
  target,
  isGone = false,
  open,
  onOpenChange,
  onCloseAutoFocus,
}: {
  target: WatchTarget;
  /** The list is no longer there as it was chosen. */
  isGone?: boolean;
  onCloseAutoFocus: (event: Event) => void;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  const mayStart = useMaySomewhere()("run:start");
  const at = target.on === "thing" ? { refId: target.refId } : { listKind: target.listKind };
  const choices = useWatchChoices(at, open);
  const groups = choices.data ? eventGroups(target, choices.data) : [];
  const offered = groups.flatMap((one) => one.events);
  const [chosen, setChosen] = useState<WatchEvent[]>([]);
  const [link, setLink] = useState<WatchLink | null>(null);
  const [startsAgent, setStartsAgent] = useState(false);
  const [ownLogin, setOwnLogin] = useState(false);
  const [task, setTask] = useState("");
  // null: never chosen. After that only the person changes it: no other agent may slip in
  // when the list is read anew.
  const [picked, setPicked] = useState<{ id: string; name: string } | "none" | null>(null);
  const agents = useStartableAgents(open && mayStart);
  // Of those they may start by hand, not all may be started by a watch.
  const allowed = mayStart ? agents.data?.filter((one) => one.byWatch) : [];
  if (startsAgent && picked === null && allowed?.length === 1) setPicked(allowed[0]);
  const wanted = picked === "none" ? null : picked;
  const agent = allowed?.find((one) => one.id === wanted?.id);
  const goneAgent = allowed && wanted && !agent ? wanted : undefined;
  const [madeId, setMadeId] = useState<string | null>(null);
  const [isOffline, setIsOffline] = useState(false);
  // One got no clear answer, and none was made since.
  const [mayBeThere, setMayBeThere] = useState(false);
  const make = useNewWatch();
  // A click may come before the button knows that it is on its way.
  const isOnItsWay = useRef(false);
  const isSeen = useRef(open);
  useEffect(() => {
    isSeen.current = open;
    return () => {
      isSeen.current = false;
    };
  }, [open]);

  const goneEvents = chosen.filter((one) => !offered.some((other) => isSame(one, other)));
  const linked = choices.data?.links.find((one) => one.kind === link?.kind);
  const isLinkGone = link !== null && !linked;
  const isBlocked =
    isGone ||
    goneEvents.length > 0 ||
    isLinkGone ||
    (link !== null && link.open && !linked?.hasOpen) ||
    (startsAgent && goneAgent !== undefined);
  const events = offered.filter((one) => chosen.some((other) => isSame(one, other)));
  const isReady =
    !isBlocked && events.length > 0 && (!startsAgent || (!!agent && task.trim() !== ""));

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!isReady || isOnItsWay.current || make.isOnItsWay()) return;
    // Known before anything is sent, so there is nothing to look for.
    setIsOffline(!onlineManager.isOnline());
    if (!onlineManager.isOnline()) {
      make.reset();
      return;
    }
    isOnItsWay.current = true;
    try {
      const made = await make.mutateAsync({
        ...(target.on === "thing"
          ? { refId: target.refId }
          : { listKind: target.listKind, openOnly: target.openOnly }),
        events,
        link,
        ...(startsAgent && agent ? { agentId: agent.id, task: task.trim() } : { ownLogin }),
      });
      setMayBeThere(false);
      if (isSeen.current) setMadeId(made.id);
      else toast.success(madeText(t));
      setChosen([]);
      setLink(null);
      setOwnLogin(false);
      setTask("");
    } catch (error) {
      // Said below, or here if nobody would see it there.
      if (!isSeen.current) toast.error(refusalText(error, startsAgent, mayBeThere, t));
      if (isUnclear(error)) setMayBeThere(true);
      // What was chosen may no longer be offered.
      else if ((error as ApiError).status === 422) void choices.refetch();
      if (startsAgent && !isUnclear(error)) void agents.refetch();
    } finally {
      isOnItsWay.current = false;
    }
  };

  const then = (byAgent: boolean) => {
    setStartsAgent(byAgent);
    // What was refused was the other one.
    make.reset();
  };

  const close = () => {
    onOpenChange(false);
    if (isOnItsWay.current) return;
    setMadeId(null);
    setIsOffline(false);
    make.reset();
  };

  return (
    <Dialog open={open} onOpenChange={(next) => (next ? onOpenChange(true) : close())}>
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>{t("Tell me when …", "Sag mir Bescheid, wenn …")}</DialogTitle>
          <DialogDescription className="[overflow-wrap:anywhere]">
            {targetText(target, t)}
          </DialogDescription>
        </DialogHeader>
        {madeId !== null ? (
          <Made id={madeId} onClose={close} />
        ) : !choices.data || (groups.length === 0 && chosen.length === 0) ? (
          <NoChoice choices={choices} />
        ) : (
          <form onSubmit={(event) => void submit(event)} className="min-w-0 space-y-4">
            <When
              target={target}
              groups={groups}
              links={choices.data.links}
              chosen={chosen}
              gone={goneEvents}
              onChange={setChosen}
            />
            {(choices.data.links.length > 0 || link) && (
              <OnlyWhile
                target={target}
                links={choices.data.links}
                link={link}
                onChange={setLink}
              />
            )}
            {(startsAgent || !!allowed?.length) && (
              <Group legend={t("Then …", "Dann …")}>
                <Tick
                  type="radio"
                  checked={!startsAgent}
                  onChange={() => then(false)}
                  text={t("tell me", "sag mir Bescheid")}
                />
                <Tick
                  type="radio"
                  checked={startsAgent}
                  onChange={() => then(true)}
                  text={t("start an agent", "starte einen Agenten")}
                />
              </Group>
            )}
            {mayStart && !allowed && agents.isError && !agents.isFetching && (
              <LoadFailed
                onRetry={() => void agents.refetch()}
                text={t(
                  "Whether an agent can be started could not be loaded.",
                  "Ob sich ein Agent starten lässt, konnte nicht geladen werden.",
                )}
              />
            )}
            {!startsAgent ? (
              <OwnLogin checked={ownLogin} onChange={setOwnLogin} />
            ) : !allowed ? (
              !agents.isError && <LoadingLine text={heldUpText(agents, t) ?? undefined} />
            ) : (
              <div className="space-y-4">
                <div className="space-y-1.5">
                  <WhichAgent
                    choice={allowed}
                    gone={goneAgent}
                    value={wanted?.id ?? ""}
                    onChange={(id) => {
                      setPicked(allowed.find((one) => one.id === id) ?? "none");
                      make.reset();
                    }}
                  />
                  {goneAgent && (
                    <Gone>
                      {fill(
                        t(
                          "A watch can no longer start {agent}.",
                          "Eine Beobachtung kann {agent} nicht mehr starten.",
                        ),
                        { agent: goneAgent.name },
                      )}
                    </Gone>
                  )}
                  {allowed.length === 0 && (
                    <Gone>
                      {t(
                        "There is no agent left that a watch may start. Choose “tell me” instead.",
                        "Es gibt keinen Agenten mehr, den eine Beobachtung starten darf. Wähle stattdessen „sag mir Bescheid“.",
                      )}
                    </Gone>
                  )}
                </div>
                <WhatToDo value={task} onChange={setTask} />
                <Note>
                  {t(
                    "The agent's department can read this task. The agent only starts if both of you may see the entry.",
                    "Die Abteilung des Agenten kann diesen Auftrag lesen. Der Agent startet nur, wenn ihr beide den Eintrag sehen dürft.",
                  )}
                </Note>
              </div>
            )}
            <div className="space-y-1.5">
              <Note>
                {/* With the own login it can take longer, which stands beside its tick. */}
                {(startsAgent || !ownLogin) &&
                  `${t("News can take about ten minutes to arrive.", "Neues kann etwa zehn Minuten brauchen.")} `}
                {t(
                  "You are only told of what you may see then.",
                  "Du erfährst nur, was du dann sehen darfst.",
                )}
              </Note>
              {target.on === "thing" && (
                <Note>
                  {t(
                    "If the entry is gone or you may no longer see it, your watch says the same in both cases:",
                    "Wenn es den Eintrag nicht mehr gibt oder du ihn nicht mehr sehen darfst, steht bei deiner Beobachtung beide Male dasselbe:",
                  )}{" "}
                  {nothingText(t)}
                </Note>
              )}
            </div>
            {(isOffline || make.isError) && (
              <p role="alert" className="text-sm text-destructive">
                {isOffline
                  ? mayBeThere
                    ? t(
                        "There is no connection. An earlier try may have been saved. Look under “My watches” in the company overview once it is back.",
                        "Es gibt keine Verbindung. Ein früherer Versuch wurde vielleicht gespeichert. Sieh in der Firmenübersicht unter „Meine Beobachtungen“ nach, sobald sie wieder da ist.",
                      )
                    : t(
                        "There is no connection. Nothing was saved. Try again once it is back.",
                        "Es gibt keine Verbindung. Es wurde nichts gespeichert. Versuch es noch einmal, sobald sie wieder da ist.",
                      )
                  : refusalText(make.error, startsAgent, mayBeThere, t)}
              </p>
            )}
            <div role="status" className="empty:hidden">
              {isBlocked && (
                <Gone>
                  {isGone
                    ? t(
                        "This list is no longer there as you chose it. Close this and choose a list again.",
                        "Diese Liste gibt es so, wie du sie gewählt hast, nicht mehr. Schließ das hier und wähle neu.",
                      )
                    : t(
                        "Something you chose is no longer offered. Change it above to go on.",
                        "Etwas, das du gewählt hast, wird nicht mehr angeboten. Ändere es oben, dann geht es weiter.",
                      )}
                </Gone>
              )}
            </div>
            <DialogFooter>
              <Button
                type="submit"
                // Not `disabled`: that would take the focus away.
                aria-disabled={!isReady || make.isSaving}
                className="aria-disabled:opacity-50"
              >
                {t("Start watching", "Beobachtung starten")}
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** While what there is to choose is read, when that failed, and where there is nothing. */
function NoChoice({ choices }: { choices: ReturnType<typeof useWatchChoices> }) {
  const t = useT();
  if (choices.data) {
    return (
      <p className="text-sm">
        {t(
          "There is nothing to watch here. No connected system reports news of this.",
          "Hier gibt es nichts zu beobachten. Kein angebundenes System meldet dazu Neues.",
        )}
      </p>
    );
  }
  if (!choices.isError || choices.isFetching) {
    return <LoadingLine text={heldUpText(choices, t) ?? undefined} />;
  }
  const silent = silentIn(choices.error);
  return refusalCode(choices.error) === "nothing_to_see" && silent.length === 0 ? (
    <p className="text-sm">{nothingText(t)}</p>
  ) : (
    <LoadFailed
      onRetry={() => void choices.refetch()}
      text={silent.length > 0 ? `${nothingText(t)} ${silentText(silent, t)}` : undefined}
    />
  );
}

function Gone({ children }: { children: ReactNode }) {
  return <p className="text-sm text-destructive [overflow-wrap:anywhere]">{children}</p>;
}

function Group({ legend, children }: { legend: string; children: ReactNode }) {
  return (
    <fieldset className="min-w-0 space-y-1">
      <legend className="mb-1 text-sm font-medium">{legend}</legend>
      {children}
    </fieldset>
  );
}

function Tick({
  type = "checkbox",
  checked,
  onChange,
  text,
  describedBy,
}: {
  type?: "checkbox" | "radio";
  checked: boolean;
  onChange: (checked: boolean) => void;
  text: string;
  describedBy?: string;
}) {
  const name = useId();
  return (
    <label className="flex cursor-pointer items-start gap-2.5 py-1 text-sm">
      <input
        type={type}
        name={type === "radio" ? "watch-then" : name}
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
        aria-describedby={describedBy}
        className="mt-0.5 shrink-0"
      />
      <span className="min-w-0 [overflow-wrap:anywhere]">{text}</span>
    </label>
  );
}

function When({
  target,
  groups,
  links,
  chosen,
  gone,
  onChange,
}: {
  target: WatchTarget;
  groups: EventGroup[];
  links: WatchChoices["links"];
  chosen: WatchEvent[];
  /** Those of them that are no longer offered. */
  gone: WatchEvent[];
  onChange: (chosen: WatchEvent[]) => void;
}) {
  const t = useT();
  const tick = (one: WatchEvent, own: boolean) => (
    <Tick
      key={keyOf(one)}
      checked={chosen.some((was) => isSame(was, one))}
      onChange={(on) => onChange(on ? [...chosen, one] : chosen.filter((was) => !isSame(was, one)))}
      text={watchEventText(one, own, t)}
    />
  );
  const ticks = ({ events, own }: EventGroup) => events.map((one) => tick(one, own));
  const goneTitle = t("No longer offered", "Nicht mehr angeboten");
  const titleOf = ({ kind, own }: EventGroup) => {
    if (!own) {
      return fill(t("Linked to this entry: {what}", "Verknüpft mit diesem Eintrag: {what}"), {
        what: watchedKinds(kind, t),
      });
    }
    return links.some((one) => one.kind === kind)
      ? t(
          "At this entry, or at one of its kind linked to it",
          "Bei diesem Eintrag oder bei einem damit verknüpften seiner Art",
        )
      : t("At this entry", "Bei diesem Eintrag");
  };
  return (
    <Group legend={t("When …", "Wenn …")}>
      {target.on === "list" ? (
        <>
          {groups.map(ticks)}
          {target.openOnly && (
            <Note>
              {t(
                "Only those that were open until then. What closes one counts too.",
                "Nur solche, die bis dahin offen waren. Auch was sie schließt, zählt.",
              )}
            </Note>
          )}
        </>
      ) : (
        <>
          {groups.map((group) => {
            const title = titleOf(group);
            return (
              <div key={group.kind} role="group" aria-label={title} className="pt-1">
                <p className="text-xs text-muted-foreground">{title}</p>
                {ticks(group)}
              </div>
            );
          })}
          <Note>
            {t(
              "Not everything here can happen at every entry.",
              "Nicht alles davon kann bei jedem Eintrag vorkommen.",
            )}
          </Note>
        </>
      )}
      {gone.length > 0 && (
        <div role="group" aria-label={goneTitle} className="pt-1">
          <p className="text-xs text-destructive">{goneTitle}</p>
          {gone.map((one) => tick(one, one.kind === ownKindOf(target)))}
        </div>
      )}
    </Group>
  );
}

function OnlyWhile({
  target,
  links,
  link,
  onChange,
}: {
  target: WatchTarget;
  links: WatchChoices["links"];
  link: WatchLink | null;
  onChange: (link: WatchLink | null) => void;
}) {
  const t = useT();
  const id = useId();
  const canBeOpen = (kind: string) => links.some((one) => one.kind === kind && one.hasOpen);
  const isGone = link !== null && !links.some((one) => one.kind === link.kind);
  return (
    <div className="space-y-1.5">
      <label htmlFor={id} className="block text-sm font-medium">
        {target.on === "thing"
          ? t(
              "Only while this is linked to the entry (optional)",
              "Nur solange das mit dem Eintrag verknüpft ist (freiwillig)",
            )
          : t(
              "Only while this is linked to it, or to its company, person or project (optional)",
              "Nur solange das damit verknüpft ist oder mit dem Unternehmen, der Person oder dem Projekt dazu (freiwillig)",
            )}
      </label>
      <select
        id={id}
        value={link?.kind ?? ""}
        onChange={({ target: { value } }) =>
          onChange(value ? { kind: value, open: canBeOpen(value) } : null)
        }
        className="h-9 w-full min-w-0 rounded-md border border-input bg-panel px-2 text-base focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring md:text-sm"
      >
        <option value="">{t("No condition", "Keine Bedingung")}</option>
        {isGone && (
          <option value={link.kind}>
            {watchedKind(link.kind, t)} · {t("No longer offered", "Nicht mehr angeboten")}
          </option>
        )}
        {inOrder(links.map((one) => one.kind)).map((kind) => (
          <option key={kind} value={kind}>
            {watchedKind(kind, t)}
          </option>
        ))}
      </select>
      {isGone && (
        <Gone>
          {fill(
            t(
              "“{what}” can no longer be chosen as a condition.",
              "„{what}“ lässt sich nicht mehr als Bedingung wählen.",
            ),
            { what: watchedKind(link.kind, t) },
          )}
        </Gone>
      )}
      {link && link.open && !isGone && !canBeOpen(link.kind) && (
        <Gone>
          {t(
            "That it is open can no longer be a condition. Untick it to go on.",
            "Dass das offen ist, geht nicht mehr als Bedingung. Nimm das Häkchen weg, dann geht es weiter.",
          )}
        </Gone>
      )}
      {link && (canBeOpen(link.kind) || link.open) && (
        <Tick
          checked={link.open}
          onChange={(open) => onChange({ ...link, open })}
          text={t("Only if it is open", "Nur wenn das offen ist")}
        />
      )}
    </div>
  );
}

function OwnLogin({ checked, onChange }: { checked: boolean; onChange: (on: boolean) => void }) {
  const t = useT();
  const id = useId();
  return (
    <div>
      <Tick
        checked={checked}
        onChange={onChange}
        describedBy={id}
        text={t(
          "Also use my own login while I am away",
          "Auch meinen eigenen Zugang nutzen, während ich weg bin",
        )}
      />
      <p id={id} className="pl-7 text-xs text-muted-foreground">
        {t(
          "Some things you may see only through your own login to a system. If you agree, oc8 looks there in your name, also at night. If not, you are not told of those things.",
          "Manches siehst du nur über deinen eigenen Zugang zu einem System. Wenn du zustimmst, sieht oc8 dort in deinem Namen nach, auch nachts. Wenn nicht, erfährst du davon nichts.",
        )}{" "}
        {t(
          "News that only your own login shows can take longer, up to a few hours in a large company.",
          "Was nur dein eigener Zugang zeigt, kann länger dauern, in einer großen Firma bis zu ein paar Stunden.",
        )}
      </p>
    </div>
  );
}

const madeText = (t: T) => t("oc8 is watching this now.", "oc8 beobachtet das jetzt.");

function Made({ id, onClose }: { id: string; onClose: () => void }) {
  const t = useT();
  // The button that was pressed is gone, and the focus with it.
  const link = useRef<HTMLAnchorElement>(null);
  useEffect(() => link.current?.focus(), []);
  return (
    <div className="space-y-3 text-sm">
      <p role="status">{madeText(t)}</p>
      <Link
        ref={link}
        to="/overview"
        search={{ watch: id }}
        onClick={onClose}
        className="text-primary hover:underline"
      >
        {t("To my watches", "Zu meinen Beobachtungen")}
      </Link>
    </div>
  );
}
