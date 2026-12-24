// The exceptions an administrator made for one agent, on its own page: which
// areas of which system it gives to whom, whatever they may see otherwise. To
// change or withdraw at any time. Not there for an agent that reaches no data
// system and has none, nor for one of somebody's personal department.
import { useState } from "react";
import { Link } from "@tanstack/react-router";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { UnmarkedWebhooks } from "@/components/data-rights/automatic-work";
import { ReleaseAgentDialog } from "@/components/data-rights/release-agent-dialog";
import { LoadFailed, LoadingLine, Warning } from "@/components/data-rights/states";
import { useReleaseTexts, useTeams } from "@/components/data-rights/use-release-texts";
import { Button } from "@/components/ui/button";
import {
  nameSharedText,
  useAgentDataRights,
  useMayManageDataRights,
  type AgentDataRights,
  type Named,
} from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";

export function AgentReleasesPanel({ agentId }: { agentId: string }) {
  // Asks for nothing without the permission, the departments included.
  return useMayManageDataRights() ? <Section agentId={agentId} /> : null;
}

function Section({ agentId }: { agentId: string }) {
  const { data, isError, refetch } = useAgentDataRights(agentId);
  const teams = useTeams();
  // The agent as it was when the dialog opened (as in the review list). The
  // dialog stays when the section goes, or its message would go with it.
  const [changing, setChanging] = useState<AgentDataRights | null>(null);
  const retry = () => void refetch();
  return (
    <>
      {changing && (
        <ReleaseAgentDialog
          agent={changing}
          teams={teams}
          endReview={false}
          onClose={() => setChanging(null)}
        />
      )}
      {data === undefined ? (
        <Panel className="p-5">{isError ? <LoadFailed onRetry={retry} /> : <LoadingLine />}</Panel>
      ) : (
        data !== null &&
        data.systems.length > 0 && (
          <Releases
            agent={data}
            teams={teams}
            onChange={() => setChanging(data)}
            onRetry={isError ? retry : null}
          />
        )
      )}
    </>
  );
}

function Releases({
  agent,
  teams,
  onChange,
  onRetry,
}: {
  agent: AgentDataRights;
  teams: Named[];
  onChange: () => void;
  onRetry: (() => void) | null;
}) {
  const t = useT();
  const { until, released } = useReleaseTexts(teams);
  return (
    <Panel className="space-y-3 p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <h3 className="font-serif text-lg">
            {t("Releases of this agent", "Freigaben dieses Agenten")}
          </h3>
          <p className="mt-1 text-sm text-muted-foreground">
            {fill(
              t(
                "Whoever is named here gets these data through {agent}, even without a login of their own.",
                "Wer hier steht, bekommt diese Daten über {agent}, auch ohne eigenen Login.",
              ),
              { agent: agent.name },
            )}
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={onChange}>
          {t("Change releases", "Freigaben ändern")}
        </Button>
      </div>
      {onRetry && <LoadFailed outdated onRetry={onRetry} />}
      {agent.reviewUntil !== null && (
        <Warning>
          <p>
            {fill(
              t(
                "The review runs until {date}. Until it ends, everyone who may ask {agent} gets everything it reaches in these systems.",
                "Die Prüfung läuft noch bis {date}. Bis sie endet, bekommt jeder, der {agent} fragen darf, alles, was er in diesen Systemen erreicht.",
              ),
              { date: until(agent.reviewUntil), agent: agent.name },
            )}{" "}
            <Link to="/governance" className="underline underline-offset-2">
              {t("To the decision", "Zur Entscheidung")}
            </Link>
          </p>
        </Warning>
      )}
      <ul className="divide-y divide-border/60 rounded-md border border-border">
        {agent.systems.map((system) => {
          const found = released(agent, system.release);
          return (
            <li key={system.toolKey} aria-label={system.label} className="px-3 py-2.5 text-sm">
              <div className="font-medium">{system.label}</div>
              {system.nameShared ? (
                <Warning>{nameSharedText(t)}</Warning>
              ) : found ? (
                <p className="text-muted-foreground">
                  {found.areas} {t("for", "für")} <span>{found.who}</span>
                </p>
              ) : (
                <p className="text-muted-foreground">
                  {t("Nothing released", "Nichts freigegeben")}
                </p>
              )}
            </li>
          );
        })}
      </ul>
      <UnmarkedWebhooks agent={agent} />
    </Panel>
  );
}
