// The agents from before data rights that still answer everybody who may ask
// them. An administrator decides for each: block it, so that only releases and
// own logins count, or release on purpose what it answers whom with. Without a
// decision the first happens on the date shown. Not there when none waits.
import { useState } from "react";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";

import { Panel } from "@/components/app-shell";
import { fill } from "@/components/connections/texts";
import { ReleaseAgentDialog } from "@/components/data-rights/release-agent-dialog";
import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/hooks/use-confirm";
import {
  areaList,
  refusalText,
  useAgentsUnderReview,
  useEnforceAgent,
  useMayManageDataRights,
  type ReviewedAgent,
} from "@/lib/data-rights-api";
import { useDepartments } from "@/lib/hooks";
import { useLang, useT } from "@/lib/i18n";
import { useOrgTimezone } from "@/lib/timezones";

export function AgentReviewList() {
  const t = useT();
  const may = useMayManageDataRights();
  const { data, isError, refetch } = useAgentsUnderReview();
  if (!may) return null;
  if (!data) {
    return (
      <Panel className="p-6">
        {isError ? (
          <>
            <p className="mb-2 text-sm font-medium">
              {t("Agents that need a decision", "Agenten, die eine Entscheidung brauchen")}
            </p>
            <LoadFailed onRetry={() => void refetch()} />
          </>
        ) : (
          <LoadingLine />
        )}
      </Panel>
    );
  }
  return data.length > 0 ? <Reviews agents={data} /> : null;
}

function Reviews({ agents }: { agents: ReviewedAgent[] }) {
  const t = useT();
  const { lang } = useLang();
  const timeZone = useOrgTimezone();
  const { data: page } = useDepartments({ pageSize: 200 });
  const enforce = useEnforceAgent();
  const { confirm, ConfirmDialog } = useConfirm();
  // The agent as it was when its dialog opened: a save reloads the list, and
  // the dialog must not change under the person's hands.
  const [releasing, setReleasing] = useState<ReviewedAgent | null>(null);
  const teams = (page?.items ?? []).filter(
    (one) => (one.kind ?? "standard") === "standard" && !one.deletedAt,
  );

  const until = (iso: string) =>
    new Date(iso).toLocaleDateString(lang === "de" ? "de-DE" : "en-GB", {
      day: "2-digit",
      month: lang === "de" ? "2-digit" : "short",
      year: "numeric",
      timeZone,
    });

  /** What is saved for the agent already, one line per system. */
  function stored(agent: ReviewedAgent): string[] {
    const named = [...agent.departments, ...teams];
    return agent.systems
      .filter(({ release }) => release.areas.length > 0)
      .map(({ label, release }) => {
        const who = release.departmentIds.map(
          (id) =>
            named.find((one) => one.id === id)?.name ??
            t("another department", "eine andere Abteilung"),
        );
        if (release.conversations) who.push(t("people from outside", "Personen von außen"));
        return fill(t("{system}: {areas} for {who}", "{system}: {areas} für {who}"), {
          system: label,
          areas: areaList(release.areas, t),
          who: who.join(", "),
        });
      });
  }

  async function block(agent: ReviewedAgent) {
    const kept = stored(agent);
    const closed = agent.systems.filter(
      ({ release }) => release.areas.length === 0 || !release.conversations,
    );
    const ok = await confirm({
      title: fill(t("Block {agent}?", "{agent} sperren?"), { agent: agent.name }),
      description: fill(
        t(
          "{agent} then only answers with what the person asking may see through their own login or a release.",
          "{agent} antwortet dann nur noch mit dem, was die fragende Person mit eigenem Login oder über eine Freigabe sehen darf.",
        ),
        { agent: agent.name },
      ),
      body: (
        <div className="space-y-2 text-sm text-muted-foreground">
          {closed.length > 0 && (
            <p>
              {fill(
                t(
                  "People from outside then get no data from {systems}.",
                  "Personen von außen bekommen dann keine Daten aus {systems}.",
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
        </div>
      ),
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
    <Panel className="p-6">
      {ConfirmDialog}
      {releasing && (
        <ReleaseAgentDialog
          agent={releasing}
          teams={teams.map(({ id, name }) => ({ id, name }))}
          onClose={() => setReleasing(null)}
        />
      )}
      <h2 className="font-serif text-lg">
        {t("Agents that need a decision", "Agenten, die eine Entscheidung brauchen")}
      </h2>
      <p className="mt-1 text-sm text-muted-foreground">
        {t(
          "Everyone who may ask these agents still gets everything the agent reaches in these systems. Block an agent or release on purpose who gets what. Without a decision it is blocked on the date shown.",
          "Wer diese Agenten fragen darf, bekommt noch alles, was der Agent in diesen Systemen erreicht. Sperre einen Agenten oder gib bewusst frei, wer was bekommt. Ohne Entscheidung wird er am genannten Datum gesperrt.",
        )}
      </p>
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
              <Fact label={t("Who can ask", "Wer fragen kann")}>
                {agent.departments.length > 0
                  ? agent.departments
                      .map((one) =>
                        fill(t("{name} ({n} of {all})", "{name} ({n} von {all})"), {
                          name: one.name,
                          n: String(one.canAsk),
                          all: String(one.members),
                        }),
                      )
                      .join(", ")
                  : t("Nobody from a department", "Niemand aus einer Abteilung")}
              </Fact>
              <Fact label={t("Blocked without a decision on", "Ohne Entscheidung gesperrt am")}>
                {until(agent.reviewUntil)}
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
          </li>
        ))}
      </ul>
    </Panel>
  );
}

function Fact({ label, children }: { label: string; children: string }) {
  return (
    <div className="text-xs text-muted-foreground">
      {label}: <span className="text-foreground">{children}</span>
    </div>
  );
}
