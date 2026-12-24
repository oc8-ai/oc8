// What one person reaches in each system, on what grounds, and which agents
// show them more than their own login and departments do. No contents. Asked
// for only once it is opened: with many agents the answer takes seconds.
import { useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { LoadFailed, LoadingLine, Warning } from "@/components/data-rights/states";
import {
  areaLabel,
  areaList,
  useMayManageDataRights,
  useMemberDataRights,
  type MemberSystem,
  type ReachingAgent,
} from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";

type T = ReturnType<typeof useT>;

function reasonText(reason: string, t: T): string {
  switch (reason) {
    case "own_login":
      return t("With the person's own login", "Mit dem eigenen Login der Person");
    case "released":
      return t("Released to the department", "Für die Abteilung freigegeben");
    case "agent_released":
      return t(
        "The agent is released to the department",
        "Der Agent ist für die Abteilung freigegeben",
      );
    case "review":
      return t(
        "The agent still waits for a decision and answers as before until then",
        "Der Agent wartet noch auf eine Entscheidung und antwortet bis dahin wie bisher",
      );
    default:
      return t("For another reason", "Aus einem anderen Grund");
  }
}

/** Why the agent answers with what: the areas of each reason in one line. */
function grounds(agent: ReachingAgent, t: T): string[] {
  const byReason = new Map<string, string[]>();
  const add = (reason: string, area: string) => {
    const text = reasonText(reason, t);
    const named = byReason.get(text) ?? [];
    if (!named.includes(area)) byReason.set(text, [...named, area]);
  };
  for (const { area, reason } of agent.areas) add(reason, areaLabel(area, t));
  if (agent.everythingReason !== null)
    add(agent.everythingReason, t("Everything else", "Alles Übrige"));
  return [...byReason].map(([reason, areas]) => `${areas.join(", ")}: ${reason}`);
}

/** Whether the lines above the agents do not explain already what it shows. */
function saysMore(agent: ReachingAgent, system: MemberSystem): boolean {
  const reasons = agent.areas.map((one) => one.reason);
  if (agent.everythingReason !== null) reasons.push(agent.everythingReason);
  return (
    agent.further ||
    reasons.some((why) => why !== "released" && !(why === "own_login" && system.ownLogin))
  );
}

export function MemberReachPanel({ memberId, name }: { memberId: string; name: string }) {
  const t = useT();
  const may = useMayManageDataRights();
  const [open, setOpen] = useState(false);
  const { data, isError, refetch } = useMemberDataRights(memberId, open);
  if (!may) return null;
  const Chevron = open ? ChevronDown : ChevronRight;
  return (
    <Panel className="p-6">
      <h3 className="font-serif text-lg">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((was) => !was)}
          className="inline-flex items-center gap-2 text-left"
        >
          <Chevron className="size-4 shrink-0 text-muted-foreground" aria-hidden />
          {fill(t("What {name} can reach", "Was {name} erreichen kann"), { name })}
        </button>
      </h3>
      {open && (
        <div className="mt-4 space-y-3">
          {isError && data && <LoadFailed outdated onRetry={() => void refetch()} />}
          {isError && !data ? (
            <LoadFailed onRetry={() => void refetch()} />
          ) : !data ? (
            <LoadingLine
              text={t(
                "Loading… With many agents this can take a few seconds.",
                "Wird geladen… Bei vielen Agenten kann das einige Sekunden dauern.",
              )}
            />
          ) : data.systems.length === 0 ? (
            <p className="text-sm text-muted-foreground">
              {t("No system with data yet.", "Noch kein System mit Daten.")}
            </p>
          ) : (
            <>
              <div className="divide-y divide-border/60 rounded-md border border-border">
                {data.systems.map((system) => (
                  <SystemReach key={system.toolKey} system={system} name={name} />
                ))}
              </div>
              <p className="text-xs text-muted-foreground">
                {t(
                  "Each area is judged alone. A question that needs two areas from two different releases can still be refused.",
                  "Jeder Bereich wird für sich geprüft. Eine Frage, die zwei Bereiche aus zwei verschiedenen Freigaben braucht, kann trotzdem abgelehnt werden.",
                )}
              </p>
            </>
          )}
        </div>
      )}
    </Panel>
  );
}

function SystemReach({ system, name }: { system: MemberSystem; name: string }) {
  const t = useT();
  const released = system.areas.filter((one) => one.departments.length > 0);
  const agents = system.agents.filter((agent) => saysMore(agent, system));
  const nothing = !system.ownLogin && released.length === 0 && system.agents.length === 0;
  return (
    <div role="group" aria-label={system.label} className="space-y-1.5 px-3 py-3 text-sm">
      <div className="font-medium">{system.label}</div>
      <p className="text-muted-foreground">
        {system.ownLogin
          ? fill(
              t(
                "Own login: yes. The system decides what {name} sees there.",
                "Eigener Login: ja. Das System entscheidet, was {name} dort sieht.",
              ),
              { name },
            )
          : t("Own login: no", "Eigener Login: nein")}
      </p>
      {system.nameShared && (
        <Warning>
          {t(
            "Several systems have this name, so no release applies here.",
            "Mehrere Systeme haben diesen Namen, deshalb gilt hier keine Freigabe.",
          )}
        </Warning>
      )}
      {released.length > 0 && (
        <ul className="space-y-0.5">
          {released.map(({ area, departments }) => (
            <li key={area}>
              {fill(
                t("{area}: released to {departments}", "{area}: freigegeben für {departments}"),
                {
                  area: areaList([area], t),
                  departments: departments.map((one) => one.name).join(", "),
                },
              )}
            </li>
          ))}
        </ul>
      )}
      {nothing && (
        <p className="text-muted-foreground">
          {fill(t("{name} reaches nothing here.", "{name} erreicht hier nichts."), { name })}
        </p>
      )}
      {agents.length > 0 && (
        <div className="pt-1">
          <div className="text-xs text-muted-foreground">
            {t("More through these agents", "Mehr über diese Agenten")}
          </div>
          <ul className="mt-1 space-y-1.5">
            {agents.map((agent) => (
              <li key={agent.id} className="rounded-md border border-border/70 px-2.5 py-2">
                <div className="font-medium">{agent.name}</div>
                {grounds(agent, t).map((line) => (
                  <div key={line} className="text-xs text-muted-foreground">
                    {line}
                  </div>
                ))}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
