// The agents from before data rights that still answer everybody who may ask
// them. An administrator decides for each: block it, so that only releases and
// own logins count, or release on purpose what it answers whom with. Without a
// decision the first happens on the date shown. Not there when none waits.
import { useState } from "react";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { SchedulesGoOn, UnmarkedWebhooks } from "@/components/data-rights/automatic-work";
import { ReleaseAgentDialog } from "@/components/data-rights/release-agent-dialog";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { useReleaseTexts, useTeams } from "@/components/data-rights/use-release-texts";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/hooks/use-confirm";
import {
  refusalText,
  useAgentsUnderReview,
  useEnforceAgent,
  useMayManageDataRights,
  type AgentDataRights,
} from "@/lib/data-rights-api";
import { useT } from "@/lib/i18n";

export function AgentReviewList() {
  const may = useMayManageDataRights();
  const { data, isError, refetch } = useAgentsUnderReview();
  if (!may) return null;
  return <Reviews agents={data} onRetry={isError ? () => void refetch() : null} />;
}

/** Stays while the list is empty: a decision about the last agent, by this
 *  person or by somebody else, empties it under an open dialog, which still
 *  has to say what came of it. `agents` undefined: not loaded. */
function Reviews({
  agents,
  onRetry,
}: {
  agents: AgentDataRights[] | undefined;
  onRetry: (() => void) | null;
}) {
  const t = useT();
  const teams = useTeams();
  const { until, released } = useReleaseTexts(teams);
  const enforce = useEnforceAgent();
  const { confirm, ConfirmDialog } = useConfirm();
  // The agent as it was when its dialog opened: a save reloads the list, and
  // the dialog must not change under the person's hands.
  const [releasing, setReleasing] = useState<AgentDataRights | null>(null);

  /** What is saved for the agent already, one line per system. */
  function stored(agent: AgentDataRights): string[] {
    return agent.systems.flatMap(({ label, release }) => {
      const found = released(agent, release);
      return found
        ? [
            fill(t("{system}: {areas} for {who}", "{system}: {areas} für {who}"), {
              system: label,
              ...found,
            }),
          ]
        : [];
    });
  }

  function whoCanAsk(agent: AgentDataRights): string {
    const who = agent.departments.map((one) =>
      fill(t("{name} ({n} of {all})", "{name} ({n} von {all})"), {
        name: one.name,
        n: String(one.canAsk),
        all: String(one.members),
      }),
    );
    if (agent.withoutDepartment > 0)
      who.push(
        fill(t("people without a department ({n})", "Personen ohne Abteilung ({n})"), {
          n: String(agent.withoutDepartment),
        }),
      );
    if (agent.outside) who.push(t("people from outside", "Personen von außen"));
    return who.join(", ") || t("Nobody in oc8", "Niemand in oc8");
  }

  async function block(agent: AgentDataRights) {
    const kept = stored(agent);
    const closed = agent.systems.filter(
      ({ release }) => release.areas.length === 0 || !release.conversations,
    );
    const ok = await confirm({
      title: fill(t("Block {agent}?", "{agent} sperren?"), { agent: agent.name }),
      description: fill(
        t(
          "Whoever asks {agent} then only gets what they may see through their own login or a release.",
          "Wer {agent} fragt, bekommt dann nur noch, was er mit eigenem Login oder über eine Freigabe sehen darf.",
        ),
        { agent: agent.name },
      ),
      body: (
        <div className="space-y-2">
          {closed.length > 0 && (
            <p>
              {fill(
                t(
                  "People from outside whom oc8 recognises as such then get no data from {systems}.",
                  "Personen von außen, die oc8 als solche erkennt, bekommen dann keine Daten aus {systems}.",
                ),
                { systems: closed.map((one) => one.label).join(", ") },
              )}
            </p>
          )}
          {kept.length > 0 && (
            <div>
              <p>
                {t("Released already and still valid:", "Schon freigegeben und weiter gültig:")}
              </p>
              <ul className="list-inside list-disc">
                {kept.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </div>
          )}
          <SchedulesGoOn />
          <UnmarkedWebhooks agent={agent} newTab />
        </div>
      ),
      bodyDescribes: true,
      confirmLabel: t("Block", "Sperren"),
      cancelLabel: t("Cancel", "Abbrechen"),
    });
    if (!ok) return;
    enforce.mutate(agent.id, {
      onSuccess: () =>
        toast.success(fill(t("{agent} is blocked", "{agent} ist gesperrt"), { agent: agent.name })),
      onError: (error) =>
        toast.error(
          fill(t("{agent} could not be blocked", "{agent} konnte nicht gesperrt werden"), {
            agent: agent.name,
          }),
          { description: refusalText(error, t) },
        ),
    });
  }

  return (
    <>
      {ConfirmDialog}
      {releasing && (
        <ReleaseAgentDialog
          agent={releasing}
          teams={teams}
          endReview
          onClose={() => setReleasing(null)}
        />
      )}
      {!agents ? (
        <Panel className="p-6">
          {onRetry ? (
            <>
              <p className="mb-2 text-sm font-medium">
                {t("Agents that need a decision", "Agenten, die eine Entscheidung brauchen")}
              </p>
              <LoadFailed onRetry={onRetry} />
            </>
          ) : (
            <LoadingLine />
          )}
        </Panel>
      ) : (
        agents.length > 0 && list(agents)
      )}
    </>
  );

  function list(agents: AgentDataRights[]) {
    return (
      <Panel className="p-6">
        <h2 className="font-serif text-lg">
          {t("Agents that need a decision", "Agenten, die eine Entscheidung brauchen")}
        </h2>
        <p className="mt-1 text-sm text-muted-foreground">
          {t(
            "Everyone who may ask these agents still gets everything the agent reaches in these systems. Block an agent or release on purpose who gets what. Without a decision it is blocked on the date shown.",
            "Wer diese Agenten fragen darf, bekommt noch alles, was der Agent in diesen Systemen erreicht. Sperre einen Agenten oder gib bewusst frei, wer was bekommt. Ohne Entscheidung wird er am genannten Datum gesperrt.",
          )}
        </p>
        {onRetry && (
          <div className="mt-3">
            <LoadFailed outdated onRetry={onRetry} />
          </div>
        )}
        <ul className="mt-4 divide-y divide-border/60 rounded-md border border-border">
          {agents.map((agent) => (
            <li
              key={agent.id}
              aria-label={agent.name}
              className="flex flex-wrap items-start justify-between gap-3 px-3 py-3 text-sm"
            >
              <div className="min-w-0 flex-1 space-y-0.5">
                <div>
                  <Link
                    to="/agents/$id"
                    params={{ id: agent.id }}
                    className="font-medium hover:underline"
                  >
                    {agent.name}
                  </Link>
                  {agent.department && (
                    <span className="text-muted-foreground"> · {agent.department.name}</span>
                  )}
                </div>
                <Fact label={t("Systems", "Systeme")}>
                  {agent.systems.map((one) => one.label).join(", ")}
                </Fact>
                <Fact label={t("Who can ask", "Wer fragen kann")}>{whoCanAsk(agent)}</Fact>
                <Fact label={t("Blocked without a decision on", "Ohne Entscheidung gesperrt am")}>
                  {agent.reviewUntil ? until(agent.reviewUntil) : ""}
                </Fact>
              </div>
              <div className="flex shrink-0 gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  disabled={enforce.isPending}
                  onClick={() => void block(agent)}
                >
                  {t("Block", "Sperren")}
                </Button>
                <Button size="sm" disabled={enforce.isPending} onClick={() => setReleasing(agent)}>
                  {t("Release on purpose", "Bewusst freigeben")}
                </Button>
              </div>
              {agent.webhooks.length > 0 && (
                <div className="basis-full">
                  <UnmarkedWebhooks agent={agent} />
                </div>
              )}
            </li>
          ))}
        </ul>
      </Panel>
    );
  }
}

function Fact({ label, children }: { label: string; children: string }) {
  return (
    <div className="text-xs text-muted-foreground">
      {label}: <span className="text-foreground">{children}</span>
    </div>
  );
}
