// Commissioning an agent about a thing. It stays mounted while it is closed, so
// that a text somebody typed is lost neither by an error nor by a slip.
import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { onlineManager } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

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
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { useRunAgent, useStartableAgents, type AgentToStartDTO, type RunDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import {
  busyText,
  heldUpText,
  nothingText,
  problemText,
  silentIn,
  silentText,
} from "./world-texts";

type T = (en: string, de: string) => string;

/** What stood in the way, and what to do. Never the server's own words. */
function refusalText(error: unknown, t: T): string {
  const status = error instanceof ApiError ? error.status : null;
  if (refusalCode(error) === "nothing_to_see") {
    const silent = silentIn(error);
    return [nothingText(t), silent.length > 0 && silentText(silent, t)].filter(Boolean).join(" ");
  }
  if (status === null || status >= 500) {
    return t(
      "No clear answer came back. Look under Activity whether the run has started before you try again.",
      "Es kam keine klare Antwort. Sieh unter Aktivität nach, ob der Lauf schon läuft, bevor du es noch einmal versuchst.",
    );
  }
  switch (status) {
    case 409:
      return t(
        "This agent still waits for approval. You can start it once somebody has approved it.",
        "Dieser Agent wartet noch auf eine Freigabe. Du kannst ihn starten, sobald ihn jemand freigegeben hat.",
      );
    case 429:
      return busyText(t);
    case 403:
    case 404:
      return t(
        "You can no longer start this agent. Choose another one.",
        "Diesen Agenten kannst du nicht mehr starten. Wähle einen anderen.",
      );
    default:
      return problemText(null, t);
  }
}

/** It stands in the way of this agent, not of another one. */
const isAboutAgent = (error: unknown) =>
  error instanceof ApiError &&
  [403, 404, 409].includes(error.status) &&
  refusalCode(error) !== "nothing_to_see";

export function CommissionDialog({
  refId,
  open,
  onOpenChange,
}: {
  refId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  const agents = useStartableAgents(open);
  const choice = agents.data;
  // null: never chosen. After that only the person changes it: a run acts in
  // real systems, so no other agent may slip in when the list is read anew.
  const [picked, setPicked] = useState<string | null>(null);
  if (picked === null && choice?.length === 1) setPicked(choice[0].id);
  const [task, setTask] = useState("");
  const [started, setStarted] = useState<{ run: RunDTO; name: string } | null>(null);
  const start = useRunAgent();
  const agent = choice?.find((one) => one.id === picked);
  const isGone = !!picked && !agent && !isAboutAgent(start.error);
  const [isOffline, setIsOffline] = useState(false);
  // A click may come before the button knows that it is on its way.
  const isOnItsWay = useRef(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!agent || !task.trim() || isOnItsWay.current) return;
    // Known before anything is sent, so there is no run to look for.
    setIsOffline(!onlineManager.isOnline());
    if (!onlineManager.isOnline()) {
      start.reset();
      return;
    }
    isOnItsWay.current = true;
    try {
      const run = await start.mutateAsync({
        agentId: agent.id,
        task: task.trim(),
        thingRefId: refId,
      });
      setStarted({ run, name: agent.name });
      setPicked(null);
      // What was added since is not in the run.
      setTask((now) => (now === task ? "" : now));
    } catch (error) {
      // Said below. The list may be out of date.
      if (error instanceof ApiError && error.status < 500) void agents.refetch();
    } finally {
      isOnItsWay.current = false;
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (next || isOnItsWay.current) return;
        setStarted(null);
        setIsOffline(false);
        start.reset();
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t("Commission an agent", "Agenten beauftragen")}</DialogTitle>
          <DialogDescription>
            {t(
              "The agent gets this entry as context, but only what both of you may see.",
              "Der Agent bekommt diesen Eintrag als Kontext, aber nur, was ihr beide sehen dürft.",
            )}
          </DialogDescription>
        </DialogHeader>
        {started ? (
          <Started {...started} />
        ) : !choice ? (
          agents.isError && !agents.isFetching ? (
            <LoadFailed onRetry={() => void agents.refetch()} />
          ) : (
            <LoadingLine text={heldUpText(agents, t) ?? undefined} />
          )
        ) : choice.length === 0 ? (
          <NobodyToAsk />
        ) : (
          <form onSubmit={(event) => void submit(event)} className="min-w-0 space-y-4">
            <WhichAgent
              choice={choice}
              value={agent?.id ?? ""}
              onChange={(id) => {
                setPicked(id);
                if (isAboutAgent(start.error)) start.reset();
              }}
            />
            {isGone && (
              <p role="status" className="text-sm">
                {t(
                  "The agent you chose can no longer be started. Choose another one.",
                  "Der gewählte Agent lässt sich nicht mehr starten. Wähle einen anderen.",
                )}
              </p>
            )}
            <WhatToDo value={task} onChange={setTask} />
            {(isOffline || start.isError) && (
              <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">
                {isOffline
                  ? t(
                      "There is no connection. Nothing was started. Try again once it is back.",
                      "Es gibt keine Verbindung. Es wurde nichts gestartet. Versuch es noch einmal, sobald sie wieder da ist.",
                    )
                  : refusalText(start.error, t)}
              </p>
            )}
            <DialogFooter>
              <Button
                type="submit"
                disabled={!agent || !task.trim()}
                // Not `disabled`: that would take the focus away.
                aria-disabled={start.isPending}
                className="aria-disabled:opacity-50"
              >
                {start.isPending ? t("Starting…", "Wird gestartet…") : t("Start", "Starten")}
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}

export function WhichAgent({
  choice,
  gone,
  value,
  onChange,
}: {
  choice: AgentToStartDTO[];
  /** Chosen before and no longer offered: it stays in sight, as what is chosen. */
  gone?: { id: string; name: string };
  value: string;
  onChange: (id: string) => void;
}) {
  const t = useT();
  const id = useId();
  return (
    <div className="space-y-1.5">
      <label htmlFor={id} className="text-sm font-medium">
        {t("Agent", "Agent")}
      </label>
      <select
        id={id}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className="h-9 w-full min-w-0 rounded-md border border-input bg-panel px-2 text-base focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring md:text-sm"
      >
        <option value="">{t("Choose an agent", "Agenten wählen")}</option>
        {gone && (
          <option value={gone.id}>
            {gone.name} · {t("No longer offered", "Nicht mehr angeboten")}
          </option>
        )}
        {choice.map((one) => (
          <option key={one.id} value={one.id}>
            {[
              one.name,
              one.roleTitle,
              one.departmentName,
              one.status === "paused" && t("Paused", "Pausiert"),
            ]
              .filter(Boolean)
              .join(" · ")}
          </option>
        ))}
      </select>
    </div>
  );
}

export function WhatToDo({ value, onChange }: { value: string; onChange: (text: string) => void }) {
  const t = useT();
  const id = useId();
  return (
    <div className="space-y-1.5">
      <label htmlFor={id} className="text-sm font-medium">
        {t("What is to be done?", "Was ist zu tun?")}
      </label>
      <Textarea id={id} rows={4} value={value} onChange={(event) => onChange(event.target.value)} />
    </div>
  );
}

export function NobodyToAsk() {
  const t = useT();
  return (
    <div className="space-y-3 text-sm">
      <p>
        {t(
          "There is no agent you may start. Create one under Agents, or ask whoever looks after the agents.",
          "Es gibt keinen Agenten, den du starten darfst. Leg unter Agenten einen an oder frag, wer die Agenten betreut.",
        )}
      </p>
      <Link to="/agents" className="text-primary hover:underline">
        {t("To the agents", "Zu den Agenten")}
      </Link>
    </div>
  );
}

function Started({ run, name }: { run: RunDTO; name: string }) {
  const t = useT();
  // The button that was pressed is gone, and the focus with it.
  const link = useRef<HTMLAnchorElement>(null);
  useEffect(() => link.current?.focus(), []);
  return (
    <div className="space-y-3 text-sm">
      <p role="status" className="[overflow-wrap:anywhere]">
        {fill(t("{agent} has the task.", "{agent} hat den Auftrag."), { agent: name })}
      </p>
      <Link
        ref={link}
        to="/agents/$id"
        params={{ id: run.agentId }}
        search={{ tab: "livelog", runId: run.id }}
        className="text-primary hover:underline"
      >
        {t("To the run", "Zum Lauf")}
      </Link>
    </div>
  );
}
