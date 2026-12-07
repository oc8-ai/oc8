// "Agent anlegen" (Copilot Agent Builder §2.3/§3.3): the Copilot's proposal for
// one new agent, from the proposal DTO. The member creates it, sends it for
// approval, or keeps typing to adjust it -- the Copilot then replaces this card
// with a new one and this one collapses to a line. In an approver's pane it is
// read-only.
import { useNavigate, Link } from "@tanstack/react-router";
import { Bot, LayoutDashboard } from "lucide-react";
import { useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  builderNoticeText,
  builderRefusalCode,
  builderRefusalText,
  useAgentBuilder,
  useApplyAgentBuilder,
  useRequestAgentBuilder,
  type AgentBuilderDTO,
  type BuilderBoardDTO,
  type BuilderTriggerDTO,
} from "@/lib/agent-builder-api";
import { describeSchedule } from "@/lib/describe-cron";
import { useMay } from "@/lib/governance-hooks";
import { useRunAgent } from "@/lib/hooks";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import type { Translate } from "@/lib/tool-labels";
import { cn } from "@/lib/utils";

function whenText(trigger: BuilderTriggerDTO, t: Translate): string {
  if (trigger.kind === "cron" && trigger.cronExpression) {
    // The zone the schedule will run in: the one proposed, else the
    // organisation's (the server fills it in); none reads as UTC.
    return describeSchedule(trigger.cronExpression, trigger.timezone, t);
  }
  if (trigger.kind === "event") {
    return t(
      `When ${trigger.eventSource ?? ""} reports ${trigger.eventType ?? ""}`,
      `Wenn ${trigger.eventSource ?? ""} ${trigger.eventType ?? ""} meldet`,
    );
  }
  return t("On demand", "Auf Abruf");
}

function decisionText(decision: string, t: Translate): string {
  switch (decision) {
    case "approval_required":
      return t("asks first", "fragt vorher");
    case "not_allowed":
      return t("never", "nie");
    case "with_limits":
      return t("within limits", "in Grenzen");
    default:
      return t("on its own", "selbstständig");
  }
}

/** What a proposal does to a dashboard: its title, datasets and block count,
 *  and whether it is new or a change. */
function BoardSection({ board, t }: { board: BuilderBoardDTO; t: Translate }) {
  return (
    <section className="space-y-1 text-sm" aria-label={t("Dashboard", "Dashboard")}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1.5 text-micro">
          <LayoutDashboard className="size-4 text-primary" aria-hidden />
          {t("Dashboard", "Dashboard")}
        </span>
        <span className="text-micro">
          {board.mode === "create" ? t("New", "Neu") : t("Changed", "Geändert")}
        </span>
      </div>
      <div className="font-medium">{board.title}</div>
      {board.datasets.length > 0 && (
        <ul className="text-xs text-muted-foreground">
          {board.datasets.map((d) => (
            <li key={d.key}>
              {d.fieldCount === 1
                ? t(`${d.key} · ${d.grain} · 1 field`, `${d.key} · ${d.grain} · 1 Feld`)
                : t(
                    `${d.key} · ${d.grain} · ${d.fieldCount} fields`,
                    `${d.key} · ${d.grain} · ${d.fieldCount} Felder`,
                  )}
            </li>
          ))}
        </ul>
      )}
      <div className="text-xs text-muted-foreground">
        {board.blockCount === 1
          ? t("1 block", "1 Block")
          : t(`${board.blockCount} blocks`, `${board.blockCount} Blöcke`)}
      </div>
    </section>
  );
}

function StatusLine({ card, t }: { card: AgentBuilderDTO; t: Translate }) {
  const map: Record<string, { dot: string; text: string }> = {
    draft: { dot: "bg-primary", text: t("Proposal", "Vorschlag") },
    awaiting_approval: {
      dot: "bg-status-warning",
      text: t("Waiting for approval", "Wartet auf Freigabe"),
    },
    applied: {
      dot: "bg-status-running",
      text: card.kind === "board" ? t("Saved", "Gespeichert") : t("Created", "Angelegt"),
    },
    rejected: { dot: "bg-status-error", text: t("Rejected", "Abgelehnt") },
    expired: { dot: "bg-status-paused", text: t("Expired", "Abgelaufen") },
  };
  const s = map[card.status] ?? map.draft;
  return (
    <span className="inline-flex items-center gap-1.5 text-micro" role="status">
      <span className={cn("size-2 rounded-full", s.dot)} aria-hidden />
      {s.text}
    </span>
  );
}

export function AgentBuilderCard({
  proposalId,
  readOnly = false,
  heading,
  onPropose,
}: {
  proposalId: string;
  readOnly?: boolean;
  /** A label above the card, shown only once the card itself is. */
  heading?: string;
  /** "Neu vorschlagen" on an expired card: sends a message to the Copilot. */
  onPropose?: (text: string) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const may = useMay();
  const navigate = useNavigate();
  const { data: card, isLoading, isError } = useAgentBuilder(proposalId);
  const apply = useApplyAgentBuilder(proposalId);
  const request = useRequestAgentBuilder(proposalId);
  const runAgent = useRunAgent();
  const [testFailed, setTestFailed] = useState(false);

  // Not found, or not this member's to see: a note, never a skeleton that
  // never resolves.
  if (isError && !card) {
    return (
      <p className="text-xs text-muted-foreground">
        {t("Preview unavailable", "Vorschau nicht verfügbar")}
      </p>
    );
  }
  if (isLoading || !card) return <Skeleton className="h-32 w-full rounded-lg" />;
  if (card.status === "superseded") {
    return (
      <p className="text-xs text-muted-foreground">
        {t("Replaced by a newer proposal", "Durch einen neueren Vorschlag ersetzt")}
      </p>
    );
  }
  const actionsAllowed = !readOnly && !card.readOnly;
  // A dashboard-only proposal creates no agent: none of the agent rows apply.
  const isBoard = card.kind === "board";
  const proposedName = isBoard ? (card.board?.title ?? "") : card.name;
  // A refusal stored on the proposal (read back after a refetch) wins over the
  // mutation's own error; any other failure still gets the generic text.
  const clientError = apply.error ?? request.error;
  const clientCode = clientError ? (builderRefusalCode(clientError) ?? "failed") : null;
  const refusal = card.refusal ?? clientCode;
  const testTask =
    card.triggers[0]?.taskText ||
    t(
      "Do a first test run and tell me briefly what you did.",
      "Mach einen ersten Probelauf und sag mir kurz, was du getan hast.",
    );

  const rows: { label: string; value: ReactNode }[] = [
    {
      label: t("Department", "Abteilung"),
      value:
        card.newDepartment && card.status !== "applied"
          ? t(`New department: ${card.departmentName}`, `Neue Abteilung: ${card.departmentName}`)
          : card.departmentName,
    },
    ...(!isBoard && card.model ? [{ label: t("Model", "Modell"), value: card.model.label }] : []),
    ...(!isBoard && card.skills.length
      ? [{ label: t("Skills", "Skills"), value: card.skills.map((s) => s.label).join(", ") }]
      : []),
    ...(isBoard
      ? []
      : [
          {
            label: t("When it works", "Wann er arbeitet"),
            value: card.triggers.length
              ? card.triggers.map((tr) => whenText(tr, t)).join(", ")
              : t("On demand", "Auf Abruf"),
          },
        ]),
    ...(isBoard
      ? []
      : card.triggers
          .filter((tr) => tr.settings?.length)
          .map((tr) => ({
            label: t("Trigger settings", "Auslöser-Einstellungen"),
            value: (
              <ul>
                {tr.settings!.map((s) => (
                  <li key={s.key}>
                    {`${resolveTranslation(s.label, s.labelTranslations, lang)}: ${s.value}`}
                  </li>
                ))}
              </ul>
            ),
          }))),
    ...(isBoard
      ? []
      : card.triggers
          .filter((tr) => tr.precondition)
          .map((tr) => ({
            label: t("Condition", "Bedingung"),
            value: t("Only if: {text}", "Nur wenn: {text}").replace(
              "{text}",
              () => tr.precondition ?? "",
            ),
          }))),
    ...(!isBoard && card.systems.length
      ? [{ label: t("Connected systems", "Systeme"), value: card.systems.join(", ") }]
      : []),
    ...(!isBoard && card.limits.length
      ? [
          {
            label: t("Never without approval", "Nie ohne Freigabe"),
            value: card.limits
              .map((l) => `${l.connectionName} · ${l.function}: ${decisionText(l.decision, t)}`)
              .join("; "),
          },
        ]
      : []),
  ];

  return (
    <>
      {heading && <div className="mb-2 text-micro">{heading}</div>}
      <section
        className="space-y-3 rounded-lg border border-border bg-card p-4"
        aria-label={
          isBoard ? t("Dashboard proposal", "Dashboard-Vorschlag") : t("New agent", "Neuer Agent")
        }
      >
        {isBoard ? (
          <div className="flex justify-end">
            <StatusLine card={card} t={t} />
          </div>
        ) : (
          <>
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-2 text-micro">
                <Bot className="size-4 text-primary" aria-hidden />
                {t("New agent", "Neuer Agent")}
              </span>
              <StatusLine card={card} t={t} />
            </div>
            <div>
              <h3 className="text-base font-semibold">{card.name}</h3>
              {card.roleTitle && <p className="text-xs text-muted-foreground">{card.roleTitle}</p>}
            </div>
          </>
        )}
        {card.board && <BoardSection board={card.board} t={t} />}
        <dl className="grid grid-cols-1 gap-x-3 gap-y-1 text-sm sm:grid-cols-[minmax(0,10rem)_1fr]">
          {rows.map((row) => (
            <div key={row.label} className="contents">
              <dt className="text-micro sm:pt-0.5">{row.label}</dt>
              <dd className="min-w-0">{row.value}</dd>
            </div>
          ))}
        </dl>
        {!isBoard && card.mission && (
          <details className="text-sm">
            <summary className="min-h-9 cursor-pointer text-muted-foreground">
              {t("Mission", "Auftrag")}
            </summary>
            <p className="mt-1 whitespace-pre-wrap">{card.mission}</p>
          </details>
        )}
        {refusal && card.status === "draft" && (
          <p role="alert" className="text-xs text-status-error">
            {builderRefusalText(refusal, card.failedStep, t, card.failedReason, card.kind)}
          </p>
        )}
        {card.status === "rejected" && (
          <p className="text-sm">
            {card.rejectedReason
              ? t(`Rejected: ${card.rejectedReason}`, `Abgelehnt: ${card.rejectedReason}`)
              : t("Rejected", "Abgelehnt")}
          </p>
        )}
        {card.status === "applied" &&
          (card.notices ?? []).map((code) => {
            const text = builderNoticeText(code, t);
            return text ? (
              <p key={code} role="status" className="text-xs text-status-warning">
                {text}
              </p>
            ) : null;
          })}
        {card.status === "applied" && card.agent && (
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <Link
                to="/agents/$id"
                params={{ id: card.agent.id }}
                className="text-sm text-primary underline-offset-2 hover:underline"
              >
                {t(`Created: ${card.agent.name}`, `Angelegt: ${card.agent.name}`)}
              </Link>
              {actionsAllowed && may("run:start") && card.agent.status !== "pending_approval" && (
                <Button
                  variant="outline"
                  disabled={runAgent.isPending}
                  onClick={() => {
                    const agentId = card.agent!.id;
                    setTestFailed(false);
                    runAgent.mutate(
                      { agentId, task: testTask },
                      {
                        onSuccess: () =>
                          void navigate({
                            to: "/agents/$id",
                            params: { id: agentId },
                            search: { tab: "live" },
                          }),
                        onError: () => setTestFailed(true),
                      },
                    );
                  }}
                >
                  {t("Test now", "Jetzt testen")}
                </Button>
              )}
            </div>
            {/* The tenant's hire gate holds it until somebody approves the hire. */}
            {card.agent.status === "pending_approval" && (
              <p className="text-xs text-muted-foreground">
                {t("Waiting for hiring approval", "Wartet auf Einstellungsfreigabe")}
              </p>
            )}
            {testFailed && (
              <p role="alert" className="text-xs text-status-error">
                {t("Could not start the test", "Konnte den Test nicht starten")}
              </p>
            )}
          </div>
        )}
        {card.status === "expired" && actionsAllowed && onPropose && (
          <Button
            variant="outline"
            onClick={() =>
              onPropose(
                t(
                  `/agent Please propose ${proposedName} again.`,
                  `/agent Schlag ${proposedName} bitte noch einmal vor.`,
                ),
              )
            }
          >
            {t("Propose again", "Neu vorschlagen")}
          </Button>
        )}
        {card.status === "draft" && actionsAllowed && (
          <div className="space-y-2">
            <div className="flex flex-wrap gap-2">
              {card.mayCreate ? (
                <Button disabled={apply.isPending} onClick={() => apply.mutate()}>
                  {!isBoard
                    ? t("Create this agent", "Anlegen")
                    : card.board?.mode === "update"
                      ? t("Apply this change", "Änderung übernehmen")
                      : t("Create this dashboard", "Dashboard anlegen")}
                </Button>
              ) : (
                card.mayRequest && (
                  <Button disabled={request.isPending} onClick={() => request.mutate()}>
                    {t("Send for approval", "Zur Freigabe senden")}
                  </Button>
                )
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              {t(
                "To adjust it, just keep typing what should be different.",
                "Zum Anpassen schreib einfach weiter, was anders sein soll.",
              )}
            </p>
          </div>
        )}
      </section>
    </>
  );
}
