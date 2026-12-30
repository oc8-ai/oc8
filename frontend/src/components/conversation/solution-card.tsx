// "Lösung" (Copilot solution architect): one proposal of new departments, new
// agents, changes to agents and a flow. The person reviews it, leaves out what
// they don't want, and creates the rest -- each part as far as their own
// permissions reach; what they may not apply says who could. Once applied it
// links what was created and opens the flow draft in the editor, unpublished.
import { Link } from "@tanstack/react-router";
import { Lightbulb, Workflow } from "lucide-react";
import { useState, type ReactNode } from "react";

import { ChangeLines } from "@/components/conversation/change-lines";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Skeleton } from "@/components/ui/skeleton";
import {
  builderRefusalText,
  builderStepReasonText,
  builderTriggerWhenText,
} from "@/lib/agent-builder-api";
import { useT } from "@/lib/i18n";
import {
  solutionChangeText,
  solutionFlowTriggerState,
  solutionFlowTriggerText,
  solutionNeedsText,
  solutionNoticeText,
  solutionRefusalCode,
  solutionStageKindText,
  solutionTargetText,
  solutionWarningText,
  useApplySolution,
  useSolution,
  type SolutionDTO,
  type SolutionPartDTO,
  type SolutionStageDTO,
} from "@/lib/solution-api";
import type { Translate } from "@/lib/tool-labels";
import { cn } from "@/lib/utils";

/** Refusals of a part `builderRefusalText` words well for a solution too. */
const BUILDER_WORDED = new Set([
  "name_taken",
  "department_unknown",
  "connection_not_allowed",
  "not_shown",
  "system_not_shown",
  "system_login_held",
  "system_limits_held",
  "model_not_allowed",
  "skill_not_allowed",
  "skill_needs_system",
  "secret_value",
]);

function StatusLine({ status, t }: { status: string; t: Translate }) {
  const map: Record<string, { dot: string; text: string }> = {
    draft: { dot: "bg-primary", text: t("Proposal", "Vorschlag") },
    applied: { dot: "bg-status-running", text: t("Created", "Angelegt") },
    expired: { dot: "bg-status-paused", text: t("Expired", "Abgelaufen") },
  };
  const s = map[status] ?? map.draft;
  return (
    <span className="inline-flex items-center gap-1.5 text-micro" role="status">
      <span className={cn("size-2 rounded-full", s.dot)} aria-hidden />
      {s.text}
    </span>
  );
}

/** Why the last apply was refused, naming the part it failed on. */
function refusalText(
  card: SolutionDTO,
  code: string,
  titleOf: (key: string) => string,
  t: Translate,
): string {
  const failed = card.refusal === code ? card.parts.find((p) => p.key === card.failedPart) : null;
  if (failed) {
    const title = titleOf(failed.key);
    let why: string | null = null;
    if (code === "flow_invalid") {
      const stages = card.issues.map((i) => i.stageId).filter((s): s is string => !!s);
      why = stages.length
        ? t(
            `the flow would not pass publishing (stage ${stages.join(", ")}).`,
            `der Flow käme so nicht durch die Veröffentlichung (Stufe ${stages.join(", ")}).`,
          )
        : t(
            "the flow would not pass publishing.",
            "der Flow käme so nicht durch die Veröffentlichung.",
          );
    } else if (code === "step_failed" && card.failedReason) {
      why = builderStepReasonText(card.failedReason, t);
    } else if (BUILDER_WORDED.has(code)) {
      why = builderRefusalText(code, null, t);
    }
    const created = failed.kind !== "change";
    if (why) {
      return created
        ? t(
            `“${title}” could not be created: ${why} Nothing was created.`,
            `„${title}“ ließ sich nicht anlegen: ${why} Es wurde nichts angelegt.`,
          )
        : t(
            `“${title}” could not be applied: ${why} Nothing was created.`,
            `„${title}“ ließ sich nicht übernehmen: ${why} Es wurde nichts angelegt.`,
          );
    }
    return created
      ? t(
          `“${title}” could not be created. Nothing was created.`,
          `„${title}“ ließ sich nicht anlegen. Es wurde nichts angelegt.`,
        )
      : t(
          `“${title}” could not be applied. Nothing was created.`,
          `„${title}“ ließ sich nicht übernehmen. Es wurde nichts angelegt.`,
        );
  }
  switch (code) {
    case "system_blocked":
      return builderRefusalText(code, null, t);
    case "already_applied":
      return t("This solution was already applied.", "Diese Lösung wurde schon angelegt.");
    case "expired":
      return t("This proposal has expired.", "Dieser Vorschlag ist abgelaufen.");
    case "not_open":
      return t("This proposal is no longer open.", "Dieser Vorschlag ist nicht mehr offen.");
    case "superseded_concurrently":
      return t(
        "Replaced by a newer proposal meanwhile.",
        "Inzwischen durch einen neueren Vorschlag ersetzt.",
      );
    case "nothing_to_apply":
      return t(
        "None of the selected parts can be created.",
        "Keiner der gewählten Teile lässt sich anlegen.",
      );
    default:
      return t(
        "The solution was not created. Try again.",
        "Die Lösung wurde nicht angelegt. Versuch es noch einmal.",
      );
  }
}

export function SolutionCard({
  proposalId,
  readOnly = false,
  onPropose,
}: {
  proposalId: string;
  readOnly?: boolean;
  /** "Neu vorschlagen" on an expired card: sends a message to the Copilot. */
  onPropose?: (text: string) => void;
}) {
  const t = useT();
  const { data: card, isLoading, isError } = useSolution(proposalId);
  const apply = useApplySolution(proposalId);
  // The parts the person unchecked; everything they may apply starts checked.
  const [excluded, setExcluded] = useState<ReadonlySet<string>>(new Set());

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

  if (card.hiddenBecause) {
    return (
      <section className="space-y-2 rounded-lg border border-border bg-card p-4">
        <div className="flex justify-end">
          <StatusLine status={card.status} t={t} />
        </div>
        <ContentWithheld because={card.hiddenBecause} />
      </section>
    );
  }

  const isDraft = card.status === "draft";
  const actionsAllowed = !readOnly && isDraft;
  const byKey = new Map(card.parts.map((p) => [p.key, p]));
  const titleOf = (key: string) => byKey.get(key)?.title || key;
  const included = (p: SolutionPartDTO) => p.allowed && !excluded.has(p.key);
  const include = card.parts.filter(included).map((p) => p.key);
  const clientCode = apply.error ? (solutionRefusalCode(apply.error) ?? "failed") : null;
  // The answer to this tab's own apply first; the stored refusal otherwise.
  const refusal = clientCode ?? card.refusal;

  /** What keeps a part from being applied, or what it will only be. */
  function verdictText(p: SolutionPartDTO): string | null {
    if (p.needs) {
      return t(
        `Needs ${solutionNeedsText(p.needs, p.departmentName, t)}`,
        `Braucht ${solutionNeedsText(p.needs, p.departmentName, t)}`,
      );
    }
    if (p.blockedBy.length) {
      const names = p.blockedBy.map(titleOf).join("“, „");
      return t(
        `Needs "${p.blockedBy.map(titleOf).join('", "')}", which will not be created`,
        `Braucht „${names}“, das nicht angelegt wird`,
      );
    }
    if (!isDraft) return null;
    const left = p.dependsOn.filter((dep) => excluded.has(dep));
    if (p.allowed && !excluded.has(p.key) && left.length) {
      return t(
        `Needs "${left.map(titleOf).join('", "')}", which you left out`,
        `Braucht „${left.map(titleOf).join("“, „")}“, das du weggelassen hast`,
      );
    }
    if (p.unpublished) {
      return t(
        "Saved as a draft: needs someone who may publish it",
        "Wird als Entwurf gespeichert: braucht jemanden, der ihn veröffentlichen darf",
      );
    }
    return null;
  }

  // Plain render helpers, not components: a component declared in here would
  // remount on every toggle and drop the checkbox's focus.
  /** One part: its include checkbox (while open), its content and its verdict. */
  function partRow(part: SolutionPartDTO, children: ReactNode) {
    const note = verdictText(part);
    return (
      <li key={part.key} className="flex gap-3">
        {isDraft && (
          <Checkbox
            className="mt-1"
            checked={included(part)}
            disabled={!actionsAllowed || !part.allowed}
            aria-label={t(`Include ${part.title}`, `${part.title} übernehmen`)}
            onCheckedChange={(value) =>
              setExcluded((prev) => {
                const next = new Set(prev);
                if (value === true) next.delete(part.key);
                else next.add(part.key);
                return next;
              })
            }
          />
        )}
        <div className="min-w-0 flex-1 space-y-1">
          {children}
          {note && (
            <p
              className={cn(
                "text-xs",
                part.allowed ? "text-status-warning" : "text-muted-foreground",
              )}
            >
              {note}
            </p>
          )}
        </div>
      </li>
    );
  }

  function group(
    label: string,
    parts: SolutionPartDTO[],
    render: (p: SolutionPartDTO) => ReactNode,
  ) {
    if (!parts.length) return null;
    return (
      <section className="space-y-2" aria-label={label}>
        <h4 className="text-micro">{label}</h4>
        <ul className="space-y-3">{parts.map((p) => partRow(p, render(p)))}</ul>
      </section>
    );
  }

  const ofKind = (kind: string) => card.parts.filter((p) => p.kind === kind);

  function agentRows(p: SolutionPartDTO): { label: string; value: string }[] {
    const department = p.newDepartment
      ? t(
          `New department: ${titleOf(p.newDepartment)}`,
          `Neue Abteilung: ${titleOf(p.newDepartment)}`,
        )
      : (p.departmentName ?? "");
    return [
      { label: t("Department", "Abteilung"), value: department },
      ...(p.model ? [{ label: t("Model", "Modell"), value: p.model }] : []),
      ...(p.skills.length ? [{ label: t("Skills", "Skills"), value: p.skills.join(", ") }] : []),
      {
        label: t("When it works", "Wann er arbeitet"),
        value: p.triggers.length
          ? p.triggers.map((tr) => builderTriggerWhenText(tr, t)).join(", ")
          : t("On demand", "Auf Abruf"),
      },
    ];
  }

  /** All that a part does; of a new agent or department, whose main things stand above it,
   *  folded, and the line says how much there is. */
  function partChanges(p: SolutionPartDTO, folded = false): ReactNode {
    const changes = p.changes ?? [];
    const count = changes.reduce(
      (sum, c) =>
        sum +
        (c.lines?.length ?? 1) +
        (c.rules?.length ?? 0) +
        (c.removed?.length ?? 0) +
        (c.ownActions?.length ?? 0),
      0,
    );
    if (!count) return null;
    const list = (
      <div className="space-y-1 text-xs">
        {changes.map((change, index) => (
          <ChangeLines key={index} change={change} />
        ))}
      </div>
    );
    if (!folded) return list;
    return (
      <details className="text-xs">
        <summary className="min-h-9 cursor-pointer text-muted-foreground">
          {t(
            "Everything it gets ({count} entries)",
            "Alles, was angelegt wird ({count} Angaben)",
          ).replace("{count}", () => String(count))}
        </summary>
        {list}
      </details>
    );
  }

  /** " · Kind · who", a handoff as " · Handoff · type → department". */
  function stageLine(stage: SolutionStageDTO): string {
    const who = stage.target ? solutionTargetText(stage.target, t) : "";
    const target = stage.handoffType
      ? who
        ? `${stage.handoffType} → ${who}`
        : stage.handoffType
      : who;
    return ` · ${solutionStageKindText(stage.kind, t)}${target ? ` · ${target}` : ""}`;
  }

  function flowBody(p: SolutionPartDTO): ReactNode {
    const n = p.stages.length;
    const diff = p.diff;
    const diffRows = diff
      ? [
          { ids: diff.added, label: t("Added stages", "Neue Stufen") },
          { ids: diff.changed, label: t("Changed stages", "Geänderte Stufen") },
          { ids: diff.removed, label: t("Removed stages", "Entfernte Stufen") },
        ].filter((row) => row.ids.length)
      : [];
    return (
      <>
        <div className="flex flex-wrap items-baseline gap-2">
          <span className="font-medium">{p.title}</span>
          <span className="text-xs text-muted-foreground">
            {n === 1 ? t("1 stage", "1 Stufe") : t(`${n} stages`, `${n} Stufen`)}
          </span>
          {p.editsFlow && (
            <span className="text-micro">{t("Change of a flow", "Änderung eines Flows")}</span>
          )}
        </div>
        {n > 0 && (
          <ol className="space-y-0.5 text-xs" aria-label={t("Stages", "Stufen")}>
            {p.stages.map((stage) => (
              <li key={stage.id} className="flex flex-wrap gap-1">
                <span className="font-medium">{stage.title || stage.id}</span>
                <span className="text-muted-foreground">{stageLine(stage)}</span>
              </li>
            ))}
          </ol>
        )}
        {diffRows.length > 0 && (
          <ul className="text-xs" aria-label={t("What changes", "Was sich ändert")}>
            {diffRows.map((row) => (
              <li key={row.label}>{`${row.label}: ${row.ids.join(", ")}`}</li>
            ))}
          </ul>
        )}
        {p.flowTriggers.length > 0 && (
          <div className="space-y-0.5 text-xs">
            <ul className="space-y-0.5" aria-label={t("Starts", "Startet durch")}>
              {p.flowTriggers.map((trigger) => {
                const state = solutionFlowTriggerState(trigger, t);
                const failed =
                  !!trigger.refusal ||
                  !!trigger.needs ||
                  trigger.status === "refused" ||
                  trigger.status === "skipped";
                return (
                  <li key={trigger.index} className="flex flex-wrap gap-1">
                    <span>{solutionFlowTriggerText(trigger, t)}</span>
                    {state && (
                      <span className={failed ? "text-status-warning" : "text-muted-foreground"}>
                        {state}
                      </span>
                    )}
                  </li>
                );
              })}
            </ul>
            {card?.status === "draft" && (
              <p className="text-muted-foreground">
                {t(
                  "Will be created switched off; switch them on in the editor after publishing.",
                  "Werden ausgeschaltet angelegt; schalte sie nach dem Veröffentlichen im Editor ein.",
                )}
              </p>
            )}
          </div>
        )}
        {p.stale && (
          <p className="text-xs text-status-warning">
            {t(
              "Someone published a newer version of this flow since. Check the draft in the editor before you publish it.",
              "Inzwischen wurde eine neuere Version dieses Flows veröffentlicht. Prüfe den Entwurf im Editor, bevor du ihn veröffentlichst.",
            )}
          </p>
        )}
      </>
    );
  }

  const flowPart = card.parts.find((p) => p.kind === "flow");
  const notices = Object.values(card.notices ?? {})
    .flat()
    .map((code) => solutionNoticeText(code, t))
    .filter((text): text is string => !!text);

  return (
    <section
      className="space-y-3 rounded-lg border border-border bg-card p-4"
      aria-label={t("Solution proposal", "Lösungsvorschlag")}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="inline-flex items-center gap-2 text-micro">
          <Lightbulb className="size-4 text-primary" aria-hidden />
          {t("Solution", "Lösung")}
        </span>
        <StatusLine status={card.status} t={t} />
      </div>
      <div className="space-y-1">
        <h3 className="text-base font-semibold">{card.summary}</h3>
        {card.rationale && (
          <p className="whitespace-pre-wrap text-sm text-muted-foreground">{card.rationale}</p>
        )}
      </div>

      {group(t("New departments", "Neue Abteilungen"), ofKind("department"), (p) => (
        <>
          <div className="font-medium">{p.title}</div>
          {p.detail && <p className="text-xs text-muted-foreground">{p.detail}</p>}
          {partChanges(p, true)}
        </>
      ))}
      {group(t("New agents", "Neue Agenten"), ofKind("agent"), (p) => (
        <>
          <div>
            <div className="font-medium">{p.title}</div>
            {p.detail && <p className="text-xs text-muted-foreground">{p.detail}</p>}
          </div>
          <dl className="grid grid-cols-1 gap-x-3 gap-y-0.5 text-sm sm:grid-cols-[minmax(0,8rem)_1fr]">
            {agentRows(p).map((row) => (
              <div key={row.label} className="contents">
                <dt className="text-micro sm:pt-0.5">{row.label}</dt>
                <dd className="min-w-0">{row.value}</dd>
              </div>
            ))}
          </dl>
          {partChanges(p, true)}
          {isDraft &&
            p.warnings.map((code) => {
              const text = solutionWarningText(code, t);
              return text ? (
                <p key={code} className="text-xs text-status-warning">
                  {text}
                </p>
              ) : null;
            })}
        </>
      ))}
      {group(t("Changes", "Änderungen"), ofKind("change"), (p) => (
        <>
          <div className="flex flex-wrap items-baseline gap-2">
            <span className="font-medium">{p.title}</span>
            <span className="text-xs text-muted-foreground">{solutionChangeText(p.detail, t)}</span>
          </div>
          {partChanges(p)}
        </>
      ))}
      {group(t("Flow", "Flow"), ofKind("flow"), flowBody)}

      {refusal && isDraft && (
        <p role="alert" className="text-xs text-status-error">
          {refusalText(card, refusal, titleOf, t)}
        </p>
      )}

      {card.status === "applied" && card.created && (
        <div className="space-y-2 text-sm">
          {Object.keys(card.created.agents).length > 0 && (
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="text-micro">{t("Created agents", "Angelegte Agenten")}</span>
              {Object.entries(card.created.agents).map(([key, id]) => (
                <Link
                  key={key}
                  to="/agents/$id"
                  params={{ id }}
                  className="text-primary underline-offset-2 hover:underline"
                >
                  {titleOf(key)}
                </Link>
              ))}
            </div>
          )}
          {Object.keys(card.created.departments).length > 0 && (
            <p>
              {t(
                `Created departments: ${Object.keys(card.created.departments).map(titleOf).join(", ")}`,
                `Angelegte Abteilungen: ${Object.keys(card.created.departments).map(titleOf).join(", ")}`,
              )}
            </p>
          )}
          {card.skipped.map((s) => (
            <p key={s.part} className="text-xs text-muted-foreground">
              {s.needs
                ? t(
                    `Skipped ${titleOf(s.part)}: needs ${solutionNeedsText(s.needs, s.departmentName, t)}`,
                    `Ausgelassen: ${titleOf(s.part)}, braucht ${solutionNeedsText(s.needs, s.departmentName, t)}`,
                  )
                : s.blockedBy.length
                  ? t(
                      `Skipped ${titleOf(s.part)}: needs "${s.blockedBy.map(titleOf).join('", "')}", which was not created`,
                      `Ausgelassen: ${titleOf(s.part)}, braucht „${s.blockedBy.map(titleOf).join("“, „")}“, das nicht angelegt wurde`,
                    )
                  : t(`Skipped ${titleOf(s.part)}`, `Ausgelassen: ${titleOf(s.part)}`)}
            </p>
          ))}
          {card.unpublished.map((u) => (
            <p key={u.part} className="text-xs text-status-warning">
              {t(
                `${titleOf(u.part)}: saved as a draft, needs someone who may publish it`,
                `${titleOf(u.part)}: als Entwurf gespeichert, braucht jemanden, der ihn veröffentlichen darf`,
              )}
            </p>
          ))}
          {notices.map((text) => (
            <p key={text} className="text-xs text-status-warning">
              {text}
            </p>
          ))}
          {/* An edit opens in its flow's editor; a reader who may not see
              flows (no flowId) gets no button rather than a new flow. */}
          {card.flowDraftId && (!flowPart?.editsFlow || flowPart.flowId) && (
            <Button asChild variant="outline">
              {flowPart?.flowId ? (
                <Link
                  to="/flows/$flowId/edit"
                  params={{ flowId: flowPart.flowId }}
                  search={{ draft: card.flowDraftId }}
                >
                  <Workflow aria-hidden />
                  {t("Open flow in editor", "Flow im Editor öffnen")}
                </Link>
              ) : (
                <Link to="/flows/new" search={{ draft: card.flowDraftId }}>
                  <Workflow aria-hidden />
                  {t("Open flow in editor", "Flow im Editor öffnen")}
                </Link>
              )}
            </Button>
          )}
        </div>
      )}

      {card.status === "expired" && !readOnly && onPropose && (
        <Button
          variant="outline"
          onClick={() =>
            onPropose(
              t(
                `/agent Please propose ${card.summary} again.`,
                `/agent Schlag ${card.summary} bitte noch einmal vor.`,
              ),
            )
          }
        >
          {t("Propose again", "Neu vorschlagen")}
        </Button>
      )}

      {actionsAllowed && (
        <div className="space-y-2">
          {card.mayApply && (
            <Button
              disabled={apply.isPending || include.length === 0}
              onClick={() => apply.mutate(include)}
            >
              {t("Create selected", "Anlegen")}
            </Button>
          )}
          <p className="text-xs text-muted-foreground">
            {t(
              "To adjust it, just keep typing what should be different.",
              "Zum Anpassen schreib einfach weiter, was anders sein soll.",
            )}
          </p>
        </div>
      )}
    </section>
  );
}
